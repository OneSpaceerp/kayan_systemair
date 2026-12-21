"""
Quotation Doc Events — kayan_systemair
======================================
Hooks into the standard ERPNext Quotation DocType to:
1. Apply quotation-level defaults to all SA items rows
2. Compute accessory total_price_eur values
3. Sum the SA item rows into the quotation totals
4. Mirror the rows into the standard items table and refresh ERPNext's totals

SA item rows are priced by hand (Rate and Amount come from the user's Excel
sheet or are typed in). Nothing on a row is calculated: the 16-step pricing
engine (pricing_engine.py) is no longer run on save.
"""

import frappe
from frappe import _
from frappe.utils import flt
from erpnext.controllers.taxes_and_totals import calculate_taxes_and_totals
from erpnext.selling.doctype.quotation.quotation import Quotation

from kayan_systemair.kayan_systemair.doctype.systemair_quotation_item.pricing_engine import (  # noqa: F401
    compute_pricing,  # kept importable; no longer run on save
)


class SystemAirTaxesAndTotals(calculate_taxes_and_totals):
    """
    ERPNext's totals, with each row's amount kept as entered.

    ERPNext rounds rate to currency precision and recomputes amount as
    rate x qty, so an amount of 100 over qty 3 would come back as 99.99 and the
    document total would drift from the SystemAir grand total.
    """

    def calculate_item_values(self):
        # Same early return as ERPNext's: on the pass after a document-level
        # discount, net_amount already carries the discount.
        if self.doc.flags.is_consolidated or self.discount_amount_applied:
            return

        amounts = [flt(item.amount) for item in self.doc.items]
        super().calculate_item_values()
        for item, amount in zip(self.doc.items, amounts):
            item.amount = item.net_amount = amount
            self._set_in_company_currency(item, ["amount", "net_amount"])


class CustomQuotation(Quotation):
    def calculate_taxes_and_totals(self):
        if self.get("is_systemair_quotation"):
            SystemAirTaxesAndTotals(self)
        else:
            super().calculate_taxes_and_totals()

    def _validate_links(self):
        # SA quotations sync a display-only items table whose item_codes and UOMs
        # may not exist as ERPNext records. Skip link validation entirely for them.
        if self.get("is_systemair_quotation"):
            return
        super()._validate_links()

    @frappe.whitelist()
    def process_item_selection(self, item_idx, reset_item_details=None, **kwargs):
        # ERPNext looks up idx in the standard items table, but for SA quotations
        # that table only holds synced rows and may not match sa_items indices.
        # Our client-side fetch_item_prices handles all item detail lookups.
        #
        # run_doc_method forwards every client arg as a keyword, so this
        # signature has to stay at least as wide as ERPNext's. **kwargs absorbs
        # arguments a later version adds (v16 already sends parentfield) rather
        # than raising TypeError and breaking item selection on every quotation.
        if self.get("is_systemair_quotation"):
            return {}
        if reset_item_details is not None:
            kwargs["reset_item_details"] = reset_item_details
        return super().process_item_selection(item_idx, **kwargs)


def before_validate(doc, method=None):
    """
    Runs before AccountsController.validate() so conversion_rate is already set
    when ERPNext checks whether to look up a Currency Exchange record.
    Also sets ignore_mandatory here (earliest possible hook) so that
    _validate_mandatory() — which may run before the validate event — is skipped.
    """
    if not doc.get("is_systemair_quotation"):
        return
    doc.flags.ignore_mandatory = True
    doc.flags.ignore_links = True
    _purge_unknown_items(doc)
    doc.currency = "EUR"
    if not flt(doc.get("sa_eur_egp_rate")):
        doc.sa_eur_egp_rate = 1.0
    doc.conversion_rate = flt(doc.sa_eur_egp_rate)



def _purge_unknown_items(doc):
    """
    Drop standard items rows whose Item does not exist.

    ERPNext resolves every row of the standard items table inside its own
    validate(), and Frappe runs a controller's validate() BEFORE the validate
    doc_event hooks. So a row naming a missing Item raises DoesNotExistError --
    surfacing as a 404 on savedocs with "Item <name> not found" -- before
    _sync_to_standard_items ever gets the chance to rebuild the table.

    Clearing them here, ahead of the controller, is what actually prevents it;
    the rows are rebuilt from sa_items later in the same save.
    """
    rows = doc.get("items") or []
    if not rows:
        return

    keep = [
        row for row in rows
        if row.get("item_code") and frappe.db.exists("Item", row.get("item_code"))
    ]
    if len(keep) != len(rows):
        doc.set("items", keep)


def before_save(doc, method=None):
    """
    Triggered on the validate event (fires before mandatory-field check).
    Only processes SA fields if is_systemair_quotation == 1.
    """
    if not doc.get("is_systemair_quotation"):
        return

    # SA quotations use sa_items for their own validation; bypass standard
    # Quotation/Items mandatory fields that may be set on this site.
    doc.flags.ignore_mandatory = True

    # ignore_mandatory skips Incoterm's reqd, so SA quotations check it here.
    if not doc.get("incoterm"):
        frappe.throw(_("Incoterm is required for SystemAir quotations"))

    _set_cost_currency(doc)

    # currency/conversion_rate already set in before_validate; re-apply defensively
    doc.currency = "EUR"
    _ensure_eur_egp_rate(doc)
    doc.conversion_rate = flt(doc.get("sa_eur_egp_rate") or 1.0)
    # SA item rows carry Rate and Amount exactly as entered or imported from
    # the Excel sheet. The pricing engine and the row defaults it relied on
    # (_apply_defaults_to_items, _compute_all_item_pricing) are not run.
    _compute_accessory_totals(doc)
    _compute_quotation_totals(doc)
    _sync_to_standard_items(doc)
    _refresh_standard_totals(doc)


def _set_cost_currency(doc):
    """Fill an empty cost_currency on SA rows (rows saved before the field
    existed). The currency itself is kept only as the field's default in
    the SystemAir Quotation Item doctype."""
    default = frappe.get_meta("SystemAir Quotation Item").get_field("cost_currency").default
    for row in doc.get("sa_items") or []:
        if not row.get("cost_currency"):
            row.cost_currency = default


def on_submit(doc, method=None):
    """Post-submit actions for SystemAir quotations."""
    if not doc.get("is_systemair_quotation"):
        return


def on_cancel(doc, method=None):
    """Post-cancel actions for SystemAir quotations."""
    if not doc.get("is_systemair_quotation"):
        return


# ---------------------------------------------------------------------------
# Private helpers
# ---------------------------------------------------------------------------

def _ensure_eur_egp_rate(doc):
    """Default sa_eur_egp_rate to 1.0 (pure EUR) if not explicitly set."""
    if not flt(doc.get("sa_eur_egp_rate")):
        doc.sa_eur_egp_rate = 1.0


def _apply_defaults_to_items(doc):
    """
    For each SA item row, fill in empty pricing fields from quotation-level defaults.
    Only fills if the field is falsy (None, 0, or empty string).
    """
    default_discount = flt(doc.get("sa_default_discount"))
    default_customs = flt(doc.get("sa_default_customs"))
    default_add_disc = flt(doc.get("sa_additional_discount"))

    for row in (doc.get("sa_items") or []):
        if not flt(row.get("supplier_discount")) and default_discount:
            row.supplier_discount = default_discount

        if not flt(row.get("additional_discount")) and default_add_disc:
            row.additional_discount = default_add_disc

        if not flt(row.get("margin_percent")):
            # Margin lives on the row. SystemAir Price Config only seeds a row
            # that has none yet; there is no quotation-level margin any more.
            try:
                config = frappe.get_cached_doc("SystemAir Price Config")
                row.margin_percent = flt(config.default_margin)
            except Exception:
                row.margin_percent = 50.0

        if not flt(row.get("customs_rate")) and default_customs:
            row.customs_rate = default_customs

        if not flt(row.get("ex_price")) and flt(row.get("germany_list_price")):
            row.ex_price = flt(row.germany_list_price)


def _compute_accessory_totals(doc):
    """
    Compute total_price_eur for each accessory:
        qty × unit_price_eur × (1 − supplier_discount/100)
    No margin, customs, or VAT — simple discounted line total.
    Linked accessories still show their own line total (for transparency)
    but are NOT added to the quotation grand total (they flow via fan chain).
    """
    for row in (doc.get("sa_accessories") or []):
        qty = flt(row.get("qty")) or 1.0
        unit_price_eur = flt(row.get("unit_price_eur"))
        supplier_discount = flt(row.get("supplier_discount"))
        row.total_price_eur = flt(unit_price_eur * qty * (1.0 - supplier_discount / 100.0), 2)


def _compute_accessory_extras(doc):
    """
    Return {sa_sn: total_linked_cost_eur} for fan rows that have linked accessories.
    Only accessories with a non-empty linked_fan_sn are counted.
    """
    extras = {}
    for row in (doc.get("sa_accessories") or []):
        sn = (row.get("linked_fan_sn") or "").strip()
        if not sn:
            continue
        disc = flt(row.get("supplier_discount"))
        cost = flt(row.get("qty")) * flt(row.get("unit_price_eur")) * (1.0 - disc / 100.0)
        extras[sn] = extras.get(sn, 0.0) + cost
    return extras


def _compute_shipping_allocation(doc, name_extras=None):
    """
    Two-pass shipping allocation (Excel COST sheet columns S, AD, AE).

    Pass 1: compute basic_ex_price for every row (including accessory extras).
    Determine total_shipping:
      - Percent of Basic mode: total_basic × sa_shipping_rate / 100
      - Lump Sum mode:         sa_total_shipping_eur (manual override)
    Pass 2: allocate proportionally — shipping_i = basic_i × total_shipping / Σbasic

    Returns dict {row.name: allocated_shipping_eur}.
    """
    name_extras = name_extras or {}
    rows = doc.get("sa_items") or []
    basics = {}
    for row in rows:
        ex = flt(row.get("ex_price"))
        if not ex:
            basics[row.name] = 0.0
            continue
        qty = flt(row.get("qty")) or 1.0
        disc = flt(row.get("supplier_discount"))
        fan_basic = flt(ex * qty * (1.0 - disc / 100.0), 4)
        acc_extra = flt(name_extras.get(row.name, 0.0), 4)
        basics[row.name] = flt(fan_basic + acc_extra, 4)

    total_basic = sum(basics.values())

    shipping_mode = doc.get("sa_shipping_mode") or "Percent of Basic"
    if shipping_mode == "Lump Sum":
        total_shipping = flt(doc.get("sa_total_shipping_eur") or 0.0, 4)
    else:
        rate = flt(doc.get("sa_shipping_rate") or 12.0)
        total_shipping = flt(total_basic * rate / 100.0, 4)

    if not total_basic:
        return {row.name: 0.0 for row in rows}

    return {
        name: flt(basic * total_shipping / total_basic, 4)
        for name, basic in basics.items()
    }


def _compute_all_item_pricing(doc):
    """Run pricing engine on every SA item row that has an EX price."""
    # Build {sa_sn: accessory_extra_eur} for linked accessories
    sn_extras = _compute_accessory_extras(doc)

    # Map sa_sn → row.name so we can look up extras by name in the shipping pass
    sn_to_name = {
        row.sa_sn: row.name
        for row in (doc.get("sa_items") or [])
        if row.get("sa_sn")
    }
    name_extras = {
        sn_to_name[sn]: amt
        for sn, amt in sn_extras.items()
        if sn in sn_to_name
    }

    shipping_map = _compute_shipping_allocation(doc, name_extras)

    errors = []
    for row in (doc.get("sa_items") or []):
        if not flt(row.get("ex_price")):
            continue
        acc_extra = flt(name_extras.get(row.name, 0.0), 4)
        row.accessories_cost_eur = flt(acc_extra, 2)
        try:
            compute_pricing(
                row, doc,
                allocated_shipping=shipping_map.get(row.name, 0.0),
                accessory_extra=acc_extra,
            )
        except frappe.ValidationError as e:
            errors.append(str(e))

    if errors:
        frappe.throw(
            _("Pricing errors:\n") + "\n".join(errors),
            frappe.ValidationError,
        )


def _compute_quotation_totals(doc):
    """
    Compute and set SA summary fields (mirrors Excel COST row-2 mirror block):
    - sa_total_basic_eur    : Σ basic_ex_price (EUR)
    - sa_total_cif_eur      : Σ cif (EUR)
    - sa_total_ddp_eur      : Σ ddp_cost (EUR)
    - sa_grand_total_eur    : Σ amount (as entered) + unlinked-accessory totals
    - sa_grand_total_egp_info: grand_total_eur × rate (when rate ≠ 1)
    """
    total_basic_eur = 0.0
    total_cif_eur = 0.0
    total_ddp_eur = 0.0
    grand_total_eur = 0.0

    for row in (doc.get("sa_items") or []):
        total_basic_eur += flt(row.get("basic_ex_price"))
        total_cif_eur   += flt(row.get("cif"))
        total_ddp_eur   += flt(row.get("ddp_cost"))
        grand_total_eur += flt(row.get("amount"))

    for row in (doc.get("sa_accessories") or []):
        # Linked accessories are already in the fan totals — skip
        if not (row.get("linked_fan_sn") or "").strip():
            grand_total_eur += flt(row.get("total_price_eur"))

    doc.sa_total_basic_eur = flt(total_basic_eur, 2)
    doc.sa_total_cif_eur   = flt(total_cif_eur, 2)
    doc.sa_total_ddp_eur   = flt(total_ddp_eur, 2)
    doc.sa_grand_total_eur = flt(grand_total_eur, 2)

    rate = flt(doc.get("sa_eur_egp_rate") or 1.0, 4)
    doc.sa_grand_total_egp_info = flt(grand_total_eur * rate, 2) if rate != 1.0 else 0.0


def _refresh_standard_totals(doc):
    """
    Recalculate ERPNext's own totals from the rows just synced.

    This hook runs after the controller's validate(), which has already
    totalled the items table as it was BEFORE the sync -- the previous save's
    rows, or on a first save the browser's single placeholder row.
    """
    if not doc.get("items"):
        return
    doc.calculate_taxes_and_totals()
    doc.set_payment_schedule()
    doc.set_total_in_words()


def _split_amount(amount, qty):
    """Return (qty, rate, amount) with amount untouched and rate = amount / qty."""
    qty = flt(qty) or 1.0
    amount = flt(amount)
    return qty, amount / qty, amount


def _sync_to_standard_items(doc):
    """
    Sync sa_items (and unlinked sa_accessories) into the standard ERPNext items table.

    Rules:
    - Linked accessories are NOT added as separate rows; their cost is already
      taken to be inside the fan's hand-entered Amount.
    - The fan row's item_name is extended with the linked accessory names so the
      print format shows "Fan Model + Accessory 1 + Accessory 2" on one line.
    - amount is the SA row's amount exactly, and rate = amount / qty, so the
      ERPNext total equals the SystemAir total even when qty was changed
      without updating Amount. Unlinked accessories follow the same rule with
      their discounted line total.
    """
    doc.set("items", [])

    # Build {sa_sn: [accessory display names]} for linked accessories
    linked_acc_names = {}
    for acc in (doc.get("sa_accessories") or []):
        sn = (acc.get("linked_fan_sn") or "").strip()
        if not sn:
            continue
        label = (acc.get("accessory_name") or acc.get("item_code") or "").strip()
        if label:
            linked_acc_names.setdefault(sn, []).append(label)

    # Cache item stock UOMs to avoid one DB hit per row. Returns None when no
    # such Item exists, which is also how rows are screened below.
    _uom_cache = {}
    def _item_uom(item_code):
        if item_code not in _uom_cache:
            _uom_cache[item_code] = frappe.db.get_value("Item", item_code, "stock_uom")
        return _uom_cache[item_code]

    skipped = []

    # Fan rows — a linked accessory's cost is already inside the fan's Amount
    for row in (doc.get("sa_items") or []):
        item_code = row.get("item_code")
        if not item_code:
            continue

        uom = _item_uom(item_code)
        if not uom:
            # No Item by this name. ERPNext resolves every row of the standard
            # items table during validate, so leaving it in makes the save fail
            # with DoesNotExistError -- a 404 that aborts the whole quotation.
            # The row stays in sa_items; only the display table skips it.
            skipped.append(item_code)
            continue

        sn = (row.get("sa_sn") or "").strip()
        base_name = row.get("item_name") or item_code
        accs = linked_acc_names.get(sn, [])
        display_name = (base_name + " + " + " + ".join(accs)) if accs else base_name

        qty, rate, amount = _split_amount(row.get("amount"), row.get("qty"))

        doc.append("items", {
            "item_code":        item_code,
            "item_name":        display_name,
            "description":      display_name,
            "qty":              qty,
            "uom":              uom,
            "conversion_factor": 1.0,
            "price_list_rate":  rate,
            "rate":             rate,
            "amount":           amount,
            "ordered_qty":      0,
        })

    # Unlinked accessories only — linked ones are already in the fan rows above
    for acc in (doc.get("sa_accessories") or []):
        item_code = acc.get("item_code")
        if not item_code:
            continue
        if (acc.get("linked_fan_sn") or "").strip():
            continue

        acc_uom = _item_uom(item_code)
        if not acc_uom:
            skipped.append(item_code)
            continue

        acc_name = (acc.get("accessory_name") or item_code).strip()
        qty, rate, amount = _split_amount(acc.get("total_price_eur"), acc.get("qty"))

        doc.append("items", {
            "item_code":        item_code,
            "item_name":        acc_name,
            "description":      acc_name,
            "qty":              qty,
            "uom":              acc_uom,
            "conversion_factor": 1.0,
            "price_list_rate":  rate,
            "rate":             rate,
            "amount":           amount,
            "ordered_qty":      0,
        })

    if skipped:
        unique = sorted(set(skipped))
        frappe.msgprint(
            _("{0} row(s) are not in the standard Items table because no Item "
              "record exists for them: {1}{2}. Run Price List Import to create "
              "them.").format(
                len(skipped),
                ", ".join(unique[:10]),
                " ..." if len(unique) > 10 else "",
            ),
            indicator="orange",
            alert=True,
        )

