# MMT Information / Overview page

The first notebook tab is a compact introduction to the Toolkit and a directory of the existing pages. It is intentionally an overview, not a second manual.

## Content

- Short description and feature summary, with direct Nexusmods and GitHub hyperlinks.
- One-line summaries of Profile Transfer, Collections, Backup / Restore, Skyrim version management, and Delete & Clean.
- A searchable, independently scrollable table with one row per game identity and the columns Game / edition, DLC / add-ons, Storefronts, and Manager compatibility note.
- Storefronts are grouped in each game row (for example Skyrim Special Edition: Steam, GOG, Epic, Xbox). Xbox refers only to the Windows Xbox app / PC Game Pass, never a console edition.
- A nested Recommended mods and plugins section links to MO2 Root Builder and MO2 FOMOD Plus.
- DLC caveat: official DLC is game-owned content, not a mod archive. MMT preserves recognized MO2 foreign DLC/Creation Club rows where available, but does not download/copy DLC as mods. Actual detection and plugin behavior remain game/manager-specific.
- Feature-specific support caveat, including Skyrim Special Edition-only version management.

## Localization

All explanatory copy and link labels are in the English catalog and have a reserved `UITEXT` placeholder in every non-English catalog. Game names, storefront names, DLC names and technical product names remain unchanged. The page refreshes its localized copy when the language selector changes.

## Accuracy boundary

The game list is the set of explicit identity mappings in the current MMT source, not a claim that every workflow is fully supported for every installation. Storefront coverage is installation- and manager-extension-dependent. Manager compatibility notes describe known constraints; feature-level availability must still be checked in each operation report.
