# Spec: `proteins` preset v5 — `protein_lyophilized` stock kind

Status: settled (grilling completed 2026-12-06)
Target preset: `presets/proteins.yaml` (`version: 4` → `version: 5`)
Migration step: `migration/presets/proteins/4-to-5/`

## 1. Motivation & scope

`presets/proteins.yaml` currently models purified protein preparations solely as liquid stocks (`protein_prep`, with `concentration_mg_ml` and `buffer`). Labs also store and receive **lyophilized protein powder** (蛋白冻干粉) — both in-house preparations lyophilized from a `protein_prep` and commercial recombinant protein powders.

This spec adds a second stock kind `protein_lyophilized` to the `proteins` part so lyophilized stocks can be tracked alongside `protein_prep` under the same `protein_construct` entity, without changing any core tables or existing `protein_prep` schema.

### In scope
- Add stock kind `protein_lyophilized` to `presets/proteins.yaml` and bump `proteins` version `4` → `5`.
- Add validation rules `MB06`, `MB07`, `MB08` for `stock_protein_lyophilized`.
- Add scripted additive migration `migration/presets/proteins/4-to-5/` (`migrate.py`, frozen `proteins-5.yaml`, `README.md`).
- Update tests (`tests/test_presets.py`, `tests/test_migrate.py`, plus end-to-end mass-unit aliquot & lyophilization/reconstitution lineage tests).
- Update documentation and schema skill (`presets/README.md`, `docs/spec/08-presets.md`, `migration/README.md`, `skills/tetramark-schema/references/presets.md`).

### Out of scope
- No changes to core tables (`stock`, `aliquot`, `aliquot_event`) or `spec_version`.
- No changes to `protein_prep` fields or rules (`MB03`, `MB04`).
- No bundle version bumps (`molbio`, `cellbio`, `angenet` do not change their `include:` list).
- No unit whitelist or unit conversion engine (core `aliquot.unit` already accepts free-form strings such as `mg`, `ug`, `g`).
- Commercial protein powders without a tracked amino-acid construct continue to use `base`'s `item` + `lot`.

## 2. Domain model & design decisions

1. **Kind name**: `protein_lyophilized` (`object: stock`, `entity_kinds: [protein_construct]`), matching the `<domain>_<form>` naming convention (`protein_prep`, `bacterial_glycerol`, `bacterial_pellet`, `cell_vial`, `cell_pellet`).
2. **Dual-source coverage (in-house + commercial)**: All 10 stock fields are **optional** (`required` is never set). In-house lyophilized preps fill purification/lyophilization fields; commercial powders fill supplier/catalog/lot/expiry fields; both share formulation and reconstitution metadata.
3. **Per-tube dry mass lives on core `aliquot`**: Each vial/tube's dry mass (e.g. `5 mg`, `100 ug`) is stored in core `aliquot.quantity` + `aliquot.unit`, matching `bacterial_pellet`. Views (`v_stock_protein_lyophilized`) automatically aggregate `quantity_in_stock` when all in-stock tubes share a unit.
4. **Intensive concentration, not extensive volume**: Rather than storing a per-tube `original_volume_ul` on the stock (which varies when a batch is aliquoted at different fill volumes), the stock records the intensive pre-lyophilization concentration `original_protein_conc_mg_ml`. For any tube with dry mass $m$ in `aliquot.quantity`, the volume required to reconstitute back to the original 1× buffer and concentration is directly $V = m / c_{\text{orig}}$.
5. **Lyophilization & reconstitution lineage uses core stock lineage**:
   - Lyophilizing a liquid prep → create `protein_lyophilized` with `--parent <protein_prep_stock>` (and/or `--source-aliquot <prep_aliquot>`).
   - Reconstituting powder into liquid → create `protein_prep` with `--parent <lyo_stock>` (and/or `--source-aliquot <lyo_aliquot>`), then deplete the powder tube via `tm aliquot use <lyo_aliquot> <mass> mg`.
   - No custom `ref` field is added.
6. **Storage temperature & receipt date omitted**: Storage temperature is represented by the physical container/box hierarchy (consistent with `protein_prep`); receipt timing is covered by core `created_at` / `notes`.

## 3. Schema specification (`presets/proteins.yaml` v5)

Bump `version: 4` → `version: 5` and update the top-level `description` to mention both liquid preparations (`protein_prep`) and lyophilized powders (`protein_lyophilized`), keeping the BioManager attribution sentence as required by `tests/test_presets.py`.

### Kind `protein_lyophilized`

```yaml
  protein_lyophilized:
    object: stock
    description: >-
      A lyophilized protein powder stock (in-house freeze-dried preparation or
      commercial recombinant powder). Per-tube dry mass lives in the core
      aliquot quantity and unit (e.g. mg, ug).
    entity_kinds: [protein_construct]
    fields:
      original_protein_conc_mg_ml:
        type: decimal
        precision: 10
        scale: 3
        description: >-
          Protein concentration before lyophilization, in mg/mL; combined with
          per-tube mass to calculate the reconstitution volume for 1x original
          buffer.
      purification_id:
        type: string
        length: 64
        description: Identifier of the purification run/record this stock belongs to.
      purity_pct:
        type: decimal
        precision: 5
        scale: 2
        description: Estimated purity in percent (SDS-PAGE / SEC), when measured.
      formulation:
        type: string
        length: 255
        description: >-
          Pre-lyophilization buffer and lyoprotectant formulation
          (e.g. PBS pH 7.4, 5% trehalose).
      reconstitution_solvent:
        type: string
        length: 128
        description: >-
          Recommended solvent or buffer for reconstitution
          (e.g. ddH2O, 20 mM Tris pH 8.0).
      lyophilized_on:
        type: date
        description: Date the preparation was lyophilized (ISO yyyy-mm-dd).
      supplier:
        type: string
        length: 128
        description: Vendor or external source for commercial/collaborator powder.
      catalog_no:
        type: string
        length: 64
        description: Vendor catalogue / part number.
      lot_no:
        type: string
        length: 64
        description: Vendor or production lot number.
      expires_on:
        type: date
        description: Expiry date of the lyophilized stock (ISO yyyy-mm-dd); NULL when none.
```

### Rules (`MB06`–`MB08`)

`MB01`–`MB05` are already assigned (`MB01` `nucleic_acids`, `MB02` `bacteria`, `MB03`/`MB04` `proteins`, `MB05` `cell_culture`). New rules start at `MB06`:

```yaml
  - id: MB06
    description: lyophilized protein purity percentage stays in (0, 100] when recorded
    severity: fail
    sql: >-
      SELECT COUNT(*) FROM stock_protein_lyophilized
      WHERE purity_pct IS NOT NULL AND (purity_pct <= 0 OR purity_pct > 100)
    expect: {single_value: 0}

  - id: MB07
    description: a lyophilized protein stock cannot expire before it was lyophilized
    severity: fail
    sql: >-
      SELECT COUNT(*) FROM stock_protein_lyophilized
      WHERE lyophilized_on IS NOT NULL AND expires_on IS NOT NULL
        AND expires_on < lyophilized_on
    expect: {single_value: 0}

  - id: MB08
    description: lyophilized protein stocks record a positive pre-lyophilization concentration when known
    severity: fail
    sql: >-
      SELECT COUNT(*) FROM stock_protein_lyophilized
      WHERE original_protein_conc_mg_ml IS NOT NULL AND original_protein_conc_mg_ml <= 0
    expect: {single_value: 0}
```

## 4. Migration (`migration/presets/proteins/4-to-5/`)

Follow the scripted additive precedent of `migration/presets/base/2-to-3/` and the structure of `migration/presets/proteins/3-to-4/`:

- **Files**:
  - `migration/presets/proteins/4-to-5/proteins-5.yaml` — frozen byte-identical copy of `presets/proteins.yaml` v5.
  - `migration/presets/proteins/4-to-5/migrate.py` — uses `tetramark.migrate` (`MigrationStep`, `preset_args`, `vendor_preset_files`, `restore_files`, `run`, `build_plan`).
    - Precondition: `spec_version = <current>` and `preset_versions.proteins = 4`.
    - Places `proteins-5.yaml` into `<ledger>/presets/proteins.yaml`.
    - Calls `build_plan` and refuses any destructive step.
    - Applies additive DDL (`stock_protein_lyophilized`, `v_stock_protein_lyophilized`, regenerated `dolt_tests` including `MB06`–`MB08`).
    - Updates `ledger_meta` (`preset_versions.proteins = 5`, schema fingerprint, `tetramark_version`) in a single commit `migrate(ledger): proteins 4 -> 5`.
    - Supports `--dry-run` (prints SQL, writes nothing, restores files) and refuses re-run on an already-v5 ledger.
  - `migration/presets/proteins/4-to-5/README.md` — documents preconditions, backup/tag (`pre-migrate-proteins-4`), dry-run/apply commands, verification, and rollback.
- **Historical steps**: `migration/presets/proteins/3-to-4/` already vendors its own frozen `proteins-4.yaml`, so no retrofit of earlier `proteins` steps is needed (verify during implementation that no other migration folder copies the live checkout `presets/proteins.yaml`).

## 5. Tests & documentation checklist

- `tests/test_presets.py`:
  - `EXPECTED_VERSIONS["proteins"] = 5`
  - `PROTEIN_KINDS = {"protein_construct", "protein_prep", "protein_lyophilized"}`
  - `MOLBIO_VERSIONS["proteins"] = 5` and `CELLBIO_VERSIONS["proteins"] = 5`
  - Rule IDs for `"proteins"`: `["MB03", "MB04", "MB06", "MB07", "MB08"]`
  - Shape assertions for `protein_lyophilized` fields/types/optionality and `MB06`–`MB08` severities.
  - Integration test: create `protein_construct` → `protein_prep` → `protein_lyophilized` (`--parent`), add aliquots with mass units (`mg`, `ug`), verify `v_stock_protein_lyophilized.quantity_in_stock` + `unit`, reconstitute back to `protein_prep` (`--source-aliquot`) and deplete via `tm aliquot use`, and verify `MB06`–`MB08` fail on invalid values (`purity_pct <= 0` / `> 100`, `expires_on < lyophilized_on`, `original_protein_conc_mg_ml <= 0`).
- `tests/test_migrate.py`:
  - Verify `test_every_counter_step_has_one_folder_with_a_readme` passes with `4-to-5/`.
  - End-to-end test migrating a `proteins` v4 ledger to v5 (dry-run, apply, idempotent refusal on second run, `tm check` passes, new `protein_lyophilized` stock can be added post-migration).
- Documentation:
  - `presets/README.md` (catalogue table, `proteins` section)
  - `docs/spec/08-presets.md` (`proteins` version 5 entry)
  - `migration/README.md` (preset step table)
  - `skills/tetramark-schema/references/presets.md` (catalogue, stocks table, rules table)
