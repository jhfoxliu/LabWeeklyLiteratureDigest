# LabWeeklyLiteratureDigest / OGV Existing Capabilities & Feature Inventory

> **Purpose**: Authoritative baseline of what Open Genetic Viewer (OGV) and LabWeeklyLiteratureDigest ALREADY implement vs. what remains unimplemented.
> **Usage by Triage Agents (`searcher` & `auditor:triage`)**: Every candidate paper MUST be compared against this inventory to decide:
> - **`existing_feature_update`**: The paper adds a new enzyme, mutant/variant, motif/overhang rule, modification chemistry, or scoring parameter to a capability ALREADY listed below (ship as a DataPack or plugin version update — NOT a redundant standalone plugin).
> - **`new_plugin`**: The paper introduces a genuinely new nucleic-acid molecular workflow or design paradigm NOT covered below, implementable on top of `OGVKernel`.
> - **`needs_kernel_rfc`**: The paper requires extending OGV's core sequence/topology data model (e.g., multi-strand branching, lariats, Y-probes, crosslinked/catenated topologies).
> - **`rejected` / `deferred`**: Duplicates an existing capability without meaningful biochemical/design advantage, or falls outside LabWeeklyLiteratureDigest's nucleic-acid molecular-technique scope.

---

## 1. Core Kernel & Viewer Engine (`core/`, `OGVKernel`, `OGLRegistry`)

Already implemented in the host kernel (plugins consume these via `OGVKernel` rather than reimplementing them):
- **Unified Nucleic Acid Data Model**: `dsDNA`, `ssDNA`, `RNA`, and `DNA/RNA chimera` molecules; linear and circular maps; synchronized circular/linear map and base-level sequence view; multi-tab document workspace; `.gc` file format with non-destructive **overlay layers** and `recipe` provenance tracking.
- **Physical Molecular State & Constraints**:
  - Partial single-stranded regions & 5'/3' overhangs (with strand-aware editing).
  - In-place `dsDNA` nicking state tracking.
  - Non-destructive base/position chemical modification metadata (`core/modifications-core.js`).
- **Core Computation Services Exposed to Plugins**:
  - Sequence pattern/motif matching & search.
  - Oligo/primer `Tm` calculation and isolated `primer3` subprocess integration.
  - Plugin registration (`OGLRegistry`), standardized UI contracts (modals, sidebars, menus, self-declared SVG `iconPath`), and dynamic/swappable `core-plugins/` vs. external `plugins/`.

---

## 2. Decoupled Static DataPacks (`data-packs/`, 7 Built-In Packs)

Papers that primarily introduce new entries for these libraries should be classified as **`existing_feature_update`** (DataPack update):
1. **Commercial Restriction Enzymes**: Recognition sites, cut offsets, overhang geometry, methylation sensitivity.
2. **NEB Enzyme Performance Tables**: Buffer compatibility, star activity, heat inactivation, reaction conditions.
3. **Recombinases**: Standard recombinase recognition sites and recombination rules.
4. **Codon Tables**: Organism-specific codon usage and translation tables.
5. **Common Primers**: Standard sequencing/vector primer library.
6. **IDT Primer / Oligo Modifications**: Commercial 5', internal, and 3' chemical oligo modifications.
7. **Plasmid Features / Elements**: Standard promoters, origins of replication (ORI), resistance markers, terminators, and tags.

---

## 3. Existing Core Plugins (`core-plugins/`, ~15 Built-In Modules)

Papers improving or adding variants to these workflows should usually be **`existing_feature_update`** unless they introduce a fundamentally new mechanism:
- **Cloning & Assembly**:
  - Restriction digestion & ligation (sticky/blunt ends, overhang matching).
  - Multi-window **Gibson Assembly** (overlap-based seamless assembly).
- **Nucleases, Nickases & RNA/DNA Cleavage**:
  - **dsDNA Nicking** (in-place strand nicking & visualization).
  - **DNase Exonuclease** (`neb.dnase-exonuclease@1.0.0`, 5'→3' / 3'→5' exonuclease chewing).
  - **RNase H Directed Cleavage** (DNA-oligo-guided cleavage of RNA in DNA/RNA hybrids, modification-aware).
  - **RNase Digestion** (site/strand-specific RNA cleavage).
- **Template Synthesis & Topology Manipulation**:
  - **Transcription / In Vitro Transcription (IVT)**.
  - **Reverse Transcription (RT)**.
  - **Primer Extension**.
  - **Circularization** (linear-to-circular ligation/closure).
- **Modifications & Oligo/Primer Tools**:
  - **NEB CpG Methylation** (enzymatic methylation overlay & restriction sensitivity).
  - **Bioorthogonal / Chemical Conjugation Annotations** (currently modeled as single-position modification annotations).
  - **Common Primers** & **Primer Design** (via isolated `primer3`).

---

## 4. Known Unimplemented Gaps & High-Value Frontier Targets

These are **NOT yet implemented** in LabWeeklyLiteratureDigest and represent genuine high-value targets for **`new_plugin`** or **`needs_kernel_rfc`**:
1. **Programmable Gene / Base / Prime / RNA Editing Designers (`new_plugin`)**:
   - CRISPR-Cas9 / Cas12 / Cas13 / compact TnpB / IscB / Bridge RNA guide, TAM/PAM, and construct designers.
   - Adenine/Cytosine/Dual Base Editor (ABE/CBE) editing-window & bystander-profile designers.
   - Prime Editing (`pegRNA` / `epegRNA` / PBS / RTT) designers.
   - Programmable recombinase / integrase / transposase (e.g., PASTE, CAST, Bridge RNA) insertion designers.
2. **Advanced Oligo Hybridization & Multiplex Probe Designers (`new_plugin`)**:
   - Spatial/in situ hybridization probe systems: HCR, SABER, RNAscope-style split probes, padlock/RCA probes, splint ligation probes.
   - Dynamic nucleic acid circuits: toehold switches, molecular beacons, mismatch-discriminating SNP probes, DNA origami / strand-displacement routing.
3. **Site-Specific Enzymatic RNA/DNA Modification & Labeling Workflows (`new_plugin` or `existing_feature_update`)**:
   - Engineered methyltransferases (e.g., M.EcoGII, m5C/m6A writers), deaminases, pseudouridine/2'-OMe guide-directed editors, and chemo-enzymatic RNA/DNA labeling beyond standard CpG methylation.
4. **Multi-Strand Branching & Complex Molecular Topologies (`needs_kernel_rfc`)**:
   - Branched nucleic acids (splicing lariats, 2'-5' branches, Y-probes / multi-arm junctions with simultaneous hybridization), catenanes, crosslinked/bioorthogonal multi-strand conjugates, and topology sub-tabs with node-graph coordinate mapping.
5. **Advanced Assembly & Mutagenesis Frameworks (`new_plugin` or `existing_feature_update`)**:
   - High-order Golden Gate / Type IIS overhang-fidelity optimization, scarless mutagenesis/recombineering, and automated combinatorial library design rules.
