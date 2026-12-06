# proteins 4 → 5 — add the `protein_lyophilized` stock kind

Counter: `ledger_meta.preset_versions.proteins` 4 → 5. Tag before writing:
`pre-migrate-proteins-4`. One commit: `migrate(ledger): proteins 4 -> 5`.

## What changes

Version 5 of `proteins` adds a second stock kind, `protein_lyophilized`
(`entity_kinds: [protein_construct]`), for lyophilized protein powder — covering
both in-house freeze-dried preparations and commercial recombinant powders.
Per-tube dry mass lives in the core `aliquot.quantity` + `unit` (e.g. `mg`,
`ug`), and lyophilization / reconstitution lineage uses core
`stock.parent_stock_id` / `source_aliquot_id`.

Added objects and rules (purely additive — `protein_construct` and
`protein_prep` are untouched):

- Table `stock_protein_lyophilized` (10 optional columns:
  `original_protein_conc_mg_ml`, `purification_id`, `purity_pct`,
  `formulation`, `reconstitution_solvent`, `lyophilized_on`, `supplier`,
  `catalog_no`, `lot_no`, `expires_on`).
- View `v_stock_protein_lyophilized`.
- Validation rules `MB06` (`purity_pct` in `(0, 100]`), `MB07`
  (`expires_on >= lyophilized_on`), and `MB08`
  (`original_protein_conc_mg_ml > 0`), all with `severity: fail`.

## Preconditions

- `ledger_meta.spec_version` = 6 **or newer**.
- `ledger_meta.preset_versions.proteins = 4` (a second run refuses).
- `ledger_meta.preset_versions.base = 6`.
- A clean working set and a backup of the ledger directory (the restore point
  is the tag, but the preset copies are files, not Dolt content).

## Running it

```sh
# Dry run first (writes nothing, restores presets/proteins.yaml):
uv run migration/presets/proteins/4-to-5/migrate.py --ledger PATH --dry-run

# Apply in one commit:
uv run migration/presets/proteins/4-to-5/migrate.py --ledger PATH [--branch B]
```

The step:

1. places the frozen [`proteins-5.yaml`](proteins-5.yaml) over
   `<ledger>/presets/proteins.yaml` before opening the ledger;
2. computes the schema diff plan, refuses any destructive step, and creates
   `stock_protein_lyophilized` + `v_stock_protein_lyophilized`;
3. bumps `preset_versions.proteins` to 5, updates the schema fingerprint, and
   regenerates `dolt_tests` (adding `MB06`–`MB08`) in one commit.

## Verification

```sh
LEDGER=/path/to/ledger
uv run tm -l "$LEDGER" check           # no FAIL; includes rule_MB06..MB08
uv run tm -l "$LEDGER" schema plan     # schema is up to date
dolt sql -q "SELECT \`value\` FROM \`ledger_meta\` WHERE \`key\` = 'preset_versions'"   # proteins: 5
dolt sql -q "SHOW TABLES LIKE 'stock_protein_lyophilized'"                              # present
```

## Rollback

```sh
dolt reset --hard pre-migrate-proteins-4
cp migration/presets/proteins/3-to-4/proteins-4.yaml "$LEDGER/presets/proteins.yaml"
```

The preset copies are files, not Dolt content, so they have to be restored by
hand; the frozen [`../3-to-4/proteins-4.yaml`](../3-to-4/proteins-4.yaml) is
exactly the content this step moves a ledger from.
