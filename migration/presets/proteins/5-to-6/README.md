# proteins 5 → 6 — rename stock kind `protein_prep` to `protein_solution`

Counter: `ledger_meta.preset_versions.proteins` 5 → 6. Tag before writing:
`pre-migrate-proteins-5`. One commit: `migrate(ledger): proteins 5 -> 6`.

## What changes

Version 6 of `proteins` renames the liquid protein stock kind from
`protein_prep` to `protein_solution` (matching `protein_lyophilized` by naming
the physical form rather than the workflow step). `protein_construct`,
`protein_lyophilized`, and every column on the stock table stay the same.

Renamed and updated objects (driven by [`renames.yaml`](renames.yaml)):

- Table `stock_protein_prep` → `stock_protein_solution`.
- Core `stock.kind` discriminator values `'protein_prep'` → `'protein_solution'`.
- View `v_stock_protein_prep` dropped; `v_stock_protein_solution` created.
- Validation rule `MB03` updated to query `stock_protein_solution`.

## Preconditions

- `ledger_meta.spec_version` = 6 **or newer**.
- `ledger_meta.preset_versions.proteins = 5` (a second run refuses).
- `ledger_meta.preset_versions.base = 6`.
- A clean working set and a backup of the ledger directory (the restore point
  is the tag, but the preset copies are files, not Dolt content).

## Running it

```sh
# Dry run first (writes nothing, restores presets/proteins.yaml):
uv run migration/presets/proteins/5-to-6/migrate.py --ledger PATH --dry-run

# Apply in one commit:
uv run migration/presets/proteins/5-to-6/migrate.py --ledger PATH [--branch B]
```

The step:

1. places the frozen [`proteins-6.yaml`](proteins-6.yaml) over
   `<ledger>/presets/proteins.yaml` before opening the ledger;
2. computes the schema diff plan with [`renames.yaml`](renames.yaml), refuses
   any destructive step beyond the rename, and renames the table, core
   discriminator values, constraints, and view;
3. bumps `preset_versions.proteins` to 6, updates the schema fingerprint, and
   regenerates `dolt_tests` (updating `MB03`) in one commit.

## Verification

```sh
LEDGER=/path/to/ledger
uv run tm -l "$LEDGER" check           # no FAIL; MB03 checks stock_protein_solution
uv run tm -l "$LEDGER" schema plan     # schema is up to date
dolt sql -q "SELECT \`value\` FROM \`ledger_meta\` WHERE \`key\` = 'preset_versions'"   # proteins: 6
dolt sql -q "SHOW TABLES LIKE 'stock_protein_solution'"                                 # present
```

## Rollback

```sh
dolt reset --hard pre-migrate-proteins-5
cp migration/presets/proteins/4-to-5/proteins-5.yaml "$LEDGER/presets/proteins.yaml"
```

The preset copies are files, not Dolt content, so they have to be restored by
hand; the frozen [`../4-to-5/proteins-5.yaml`](../4-to-5/proteins-5.yaml) is
exactly the content this step moves a ledger from.
