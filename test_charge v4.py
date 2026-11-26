from odoo import _, fields, models
from odoo.exceptions import UserError


class TestChargeStep(models.Model):
    # Nom aligné sur la base de test (modèle déjà créé sous e3k.test.charge.step).
    _name = "e3k.test.charge.step"
    _description = "Étape du flux TEST CHARGE"
    _order = "sequence, id"

    picking_type_id = fields.Many2one(
        "stock.picking.type", required=True, ondelete="cascade", index=True
    )
    sequence = fields.Integer(default=10)
    workcenter_id = fields.Many2one(
        "mrp.workcenter", string="Centre de travail", required=True
    )
    duration_expected = fields.Float(string="Durée prévue (min)", default=60.0)


class StockPickingType(models.Model):
    _inherit = "stock.picking.type"

    allow_test_charge = fields.Boolean(
        string="Bouton TEST CHARGE",
        help="Affiche le bouton TEST CHARGE sur les transferts de ce type une fois validés.",
    )
    test_charge_picking_type_id = fields.Many2one(
        "stock.picking.type",
        string="Type de transfert vers Charge",
        domain=[("code", "=", "internal")],
        help="Type de transfert interne utilisé (ex. Charge Batteries Usagées, MO-CH).",
    )
    test_charge_mo_type_id = fields.Many2one(
        "stock.picking.type",
        string="Type de MO de retour",
        domain=[("code", "=", "mrp_operation")],
        help="Type de fabrication utilisé pour la MO de retour (ex. Réparation Client, MO-RC).",
    )
    stock_direct_picking_type_id = fields.Many2one(
        "stock.picking.type",
        string="Type de transfert vers Stock (sans test)",
        domain=[("code", "=", "internal")],
        help="Transfert interne utilisé par le bouton VERS BN/STOCK : "
        "de l'emplacement du retour vers la destination par défaut de ce type (ex. BN/Stock).",
    )
    test_charge_step_ids = fields.One2many(
        "e3k.test.charge.step",
        "picking_type_id",
        string="Flux TEST CHARGE",
        help="Centres de travail créés dans la MO, dans l'ordre.",
    )


class MrpProduction(models.Model):
    _inherit = "mrp.production"

    is_used_battery = fields.Boolean(
        string="Usagé",
        copy=False,
        help="MO créée depuis un retour client (flux TEST CHARGE).",
    )
    return_picking_id = fields.Many2one(
        "stock.picking",
        string="Retour client d'origine",
        copy=False,
        index=True,
    )

    def _check_sn_uniqueness(self):
        # Une batterie retournée repasse par la fabrication avec son même lot.
        for production in self:
            if production.is_used_battery:
                continue
            super(MrpProduction, production)._check_sn_uniqueness()


class StockPicking(models.Model):
    _inherit = "stock.picking"

    test_charge_mo_ids = fields.One2many(
        "mrp.production", "return_picking_id", string="MO TEST CHARGE", copy=False
    )
    test_charge_mo_count = fields.Integer(compute="_compute_test_charge_mo_count")
    stock_direct_picking_id = fields.Many2one(
        "stock.picking",
        string="Transfert vers Stock (sans test)",
        copy=False,
        readonly=True,
    )

    def _compute_test_charge_mo_count(self):
        for picking in self:
            picking.test_charge_mo_count = len(picking.test_charge_mo_ids)

    # ------------------------------------------------------------------
    def action_test_charge(self):
        self.ensure_one()
        ptype = self.picking_type_id
        if not ptype.allow_test_charge:
            raise UserError(_("Ce type de transfert n'utilise pas le bouton TEST CHARGE."))
        if self.state != "done":
            raise UserError(_("Validez d'abord le retour avant de lancer le TEST CHARGE."))
        if self.test_charge_mo_ids:
            raise UserError(_("Un TEST CHARGE a déjà été lancé pour ce retour."))
        if self.stock_direct_picking_id:
            raise UserError(_("Ce retour a déjà été envoyé directement en stock."))
        if not ptype.test_charge_picking_type_id or not ptype.test_charge_mo_type_id:
            raise UserError(
                _("Configurez le type de transfert vers Charge et le type de MO sur le type d'opération %s.")
                % ptype.display_name
            )
        if not ptype.test_charge_step_ids:
            raise UserError(
                _("Aucune étape configurée dans le flux TEST CHARGE du type d'opération %s.")
                % ptype.display_name
            )

        lines = self.move_line_ids.filtered(lambda ml: ml.picked and ml.quantity > 0)
        if not lines:
            raise UserError(_("Aucune quantité reçue sur ce retour."))

        # L'équipe de vente peut ne pas avoir les droits Inventaire/Fabrication :
        # création en sudo, l'utilisateur reste l'auteur du message du chatter.
        picking_su = self.sudo()
        lines = lines.sudo()
        picking_su._test_charge_check_stock(lines)
        internal = picking_su._test_charge_create_internal_transfer(lines)
        productions = self.env["mrp.production"].sudo()
        for line in lines:
            productions |= picking_su._test_charge_create_production(line)

        self.message_post(
            body=_("TEST CHARGE lancé : transfert %(pick)s et MO %(mos)s.")
            % {
                "pick": internal.name,
                "mos": ", ".join(productions.mapped("name")),
            }
        )
        return True

    def action_stock_direct(self):
        """Envoie directement la batterie retournée vers BN/Stock, sans
        passer par le TEST CHARGE ni par aucune MO."""
        self.ensure_one()
        ptype = self.picking_type_id
        if not ptype.allow_test_charge:
            raise UserError(_("Ce type de transfert n'utilise pas ce bouton."))
        if self.state != "done":
            raise UserError(_("Validez d'abord le retour avant de l'envoyer en stock."))
        if self.test_charge_mo_ids:
            raise UserError(_("Un TEST CHARGE a déjà été lancé pour ce retour."))
        if self.stock_direct_picking_id:
            raise UserError(_("Ce retour a déjà été envoyé directement en stock."))
        if not ptype.stock_direct_picking_type_id:
            raise UserError(
                _("Configurez le type de transfert vers Stock sur le type d'opération %s.")
                % ptype.display_name
            )

        lines = self.move_line_ids.filtered(lambda ml: ml.picked and ml.quantity > 0)
        if not lines:
            raise UserError(_("Aucune quantité reçue sur ce retour."))

        picking_su = self.sudo()
        lines = lines.sudo()
        picking_su._test_charge_check_stock(lines)
        internal = picking_su._test_charge_create_internal_transfer(
            lines, ptype.stock_direct_picking_type_id
        )
        picking_su.stock_direct_picking_id = internal.id
        self.message_post(
            body=_("Envoyé directement en stock : transfert %s.") % internal.name
        )
        return True

    def action_view_test_charge_mo(self):
        self.ensure_one()
        action = self.env["ir.actions.actions"]._for_xml_id("mrp.mrp_production_action")
        mos = self.test_charge_mo_ids
        if len(mos) == 1:
            action["views"] = [(False, "form")]
            action["res_id"] = mos.id
        else:
            action["domain"] = [("id", "in", mos.ids)]
        return action

    # ------------------------------------------------------------------
    def _test_charge_check_stock(self, lines):
        """Vérifie que la batterie est bien dans l'emplacement du retour."""
        for line in lines:
            domain = [
                ("product_id", "=", line.product_id.id),
                ("location_id", "child_of", self.location_dest_id.id),
            ]
            if line.lot_id:
                domain.append(("lot_id", "=", line.lot_id.id))
            qty = sum(self.env["stock.quant"].search(domain).mapped("quantity"))
            if qty < line.quantity:
                raise UserError(
                    _("La batterie %(p)s (lot %(l)s) n'est pas dans %(loc)s.")
                    % {
                        "p": line.product_id.display_name,
                        "l": line.lot_id.name or "-",
                        "loc": self.location_dest_id.display_name,
                    }
                )

    def _test_charge_create_internal_transfer(self, lines, ptype=None):
        ptype = ptype or self.picking_type_id.test_charge_picking_type_id
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": ptype.id,
                "location_id": self.location_dest_id.id,
                "location_dest_id": ptype.default_location_dest_id.id,
                "origin": self.name,
                "move_ids": [
                    (
                        0,
                        0,
                        {
                            "name": line.product_id.display_name,
                            "product_id": line.product_id.id,
                            "product_uom": line.product_uom_id.id,
                            "product_uom_qty": line.quantity,
                            "location_id": self.location_dest_id.id,
                            "location_dest_id": ptype.default_location_dest_id.id,
                        },
                    )
                    for line in lines
                ],
            }
        )
        picking.action_confirm()
        picking.action_assign()
        # Reprend les lots du retour sur les lignes de mouvement.
        for move in picking.move_ids:
            src_lines = lines.filtered(lambda l: l.product_id == move.product_id)
            for ml, src in zip(move.move_line_ids, src_lines):
                ml.write({"lot_id": src.lot_id.id, "quantity": src.quantity, "picked": True})
        picking.with_context(skip_backorder=True, skip_sms=True).button_validate()
        return picking

    def _test_charge_create_production(self, line):
        product = line.product_id
        ptype = self.picking_type_id
        mo_type = ptype.test_charge_mo_type_id
        # BN/Charge : destination du transfert = source de la MO.
        src_loc = ptype.test_charge_picking_type_id.default_location_dest_id
        company = self.company_id

        production = self.env["mrp.production"].create(
            {
                "product_id": product.id,
                "product_qty": line.quantity,
                "product_uom_id": line.product_uom_id.id,
                "bom_id": False,
                "picking_type_id": mo_type.id,
                # Pièces ajoutées à la main : prises dans BN/Stock par défaut.
                # (La batterie retournée garde BN/Charge sur sa propre ligne.)
                "location_src_id": mo_type.default_location_src_id.id,
                "location_dest_id": mo_type.default_location_dest_id.id,
                "origin": self.name,
                "is_used_battery": True,
                "return_picking_id": self.id,
                "lot_producing_id": line.lot_id.id or False,
            }
        )
        # La batterie retournée est le seul composant : prise dans BN/Charge.
        # Les pièces posées en réparation sont ajoutées à la main sur la MO.
        raw = self.env["stock.move"].create(
            {
                "name": product.display_name,
                "product_id": product.id,
                "product_uom": line.product_uom_id.id,
                "product_uom_qty": line.quantity,
                "location_id": src_loc.id,
                "location_dest_id": product.with_company(company).property_stock_production.id,
                "raw_material_production_id": production.id,
                "picking_type_id": mo_type.id,
                "company_id": company.id,
                "warehouse_id": mo_type.warehouse_id.id,
                "origin": production.name,
                "group_id": production.procurement_group_id.id,
                "state": "draft",
                "procure_method": "make_to_stock",
            }
        )
        production.action_confirm()
        self.env["stock.move.line"].create(
            {
                "move_id": raw.id,
                "product_id": product.id,
                "product_uom_id": line.product_uom_id.id,
                "quantity": line.quantity,
                "lot_id": line.lot_id.id or False,
                "location_id": src_loc.id,
                "location_dest_id": raw.location_dest_id.id,
            }
        )
        self._test_charge_build_workorders(production)
        return production

    def _test_charge_build_workorders(self, production):
        """Crée les OT du flux retour configuré sur le type d'opération."""
        steps = self.picking_type_id.test_charge_step_ids
        production.workorder_ids.unlink()
        previous = self.env["mrp.workorder"]
        for step in steps:
            wc = step.workcenter_id
            wo = self.env["mrp.workorder"].create(
                {
                    "name": wc.name,
                    "production_id": production.id,
                    "workcenter_id": wc.id,
                    "product_uom_id": production.product_uom_id.id,
                    "duration_expected": step.duration_expected,
                    "blocked_by_workorder_ids": [(6, 0, previous.ids)],
                }
            )
            previous = wo
        production.workorder_ids[:1].state = "ready"
