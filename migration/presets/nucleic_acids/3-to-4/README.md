# nucleic_acids 3 → 4 — rename stock kind `plasmid_prep` to `plasmid_solution`

Counter: `ledger_meta.preset_versions.nucleic_acids` 3 → 4. Tag before writing:
`pre-migrate-nucleic_acids-3`. One commit: `migrate(ledger): nucleic_acids 3 -> 4`.

## What changes

Version 4 of `nucleic_acids` renames the plasmid DNA stock kind from
`plasmid_prep` to `plasmid_solution` (naming the physical form rather than the
workflow step). `plasmid`, `oligo`, `oligo_stock`, rule `MB01`, and every
column on the stock table stay the same.

Renamed objects (driven by [`renames.yaml`](renames.yaml)):

- Table `stock_plasmid_prep` → `stock_plasmid_solution`.
- Core `stock.kind` discriminator values `'plasmid_prep'` → `'plasmid_solution'`.
- View `v_stock_plasmid_prep` dropped; `v_stock_plasmid_solution` created.

## Preconditions

- `ledger_meta.spec_version` = 6 **or newer**.
- `ledger_meta.preset_versions.nucleic_acids = 3` (a second run refuses).
- `ledger_meta.preset_versions.base = 6`.
- A clean working set and a backup of the ledger directory (the restore point
  is the tag, but the preset copies are files, not Dolt content).

## Running it

```sh
# Dry run first (writes nothing, restores presets/nucleic_acids.yaml):
uv run migration/presets/nucleic_acids/3-to-4/migrate.py --ledger PATH --dry-run

# Apply in one commit:
uv run migration/presets/nucleic_acids/3-to-4/migrate.py --ledger PATH [--branch B]
```

The step:

1. places the frozen [`nucleic_acids-4.yaml`](nucleic_acids-4.yaml) over
   `<ledger>/presets/nucleic_acids.yaml` before opening the ledger;
2. computes the schema diff plan with [`renames.yaml`](renames.yaml), refuses
   any destructive step beyond the rename, and renames the table, core
   discriminator values, constraints, and view;
3. bumps `preset_versions.nucleic_acids` to 4, updates the schema fingerprint,
   and regenerates `dolt_tests` in one commit.

## Verification

```sh
LEDGER=/path/to/ledger
uv run tm -l "$LEDGER" check           # no FAIL
uv run tm -l "$LEDGER" schema plan     # schema is up to date
dolt sql -q "SELECT \`value\` FROM \`ledger_meta\` WHERE \`key\` = 'preset_versions'"   # nucleic_acids: 4
dolt sql -q "SHOW TABLES LIKE 'stock_plasmid_solution'"                                 # present
```

## Rollback

```sh
dolt reset --hard pre-migrate-nucleic_acids-3
cp migration/presets/nucleic_acids/3-to-4/nucleic_acids-3.yaml "$LEDGER/presets/nucleic_acids.yaml"
```

The preset copies are files, not Dolt content, so they have to be restored by
hand; the frozen [`nucleic_acids-3.yaml`](nucleic_acids-3.yaml) is exactly the
content this step moves a ledger from.
