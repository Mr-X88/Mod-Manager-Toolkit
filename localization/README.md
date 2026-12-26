# Localization worklists

These JSON files are development and test inputs for localization audits and placeholder-reservation tooling. They are not runtime language catalogs. Keep them synchronized with `languages/en.json`; the test suite validates their keys and source text.

- `worklists/LOCALIZATION_LONG_TEXT_WORKLIST.json`
- `worklists/LOCALIZATION_UI_TEXT_WORKLIST.json`


## Names that must remain in English

The UI worklist deliberately excludes the keys listed in
`LOCALIZATION_UI_TEXT_WORKLIST.json` under `non_translatable_display_name_keys`.
They cover official DLC/title strings and manager/source identifiers whose
canonical spelling must be preserved in every locale. Their former translated
values are retained in `non_translatable_display_name_entries` for audit history.
Do not add these keys back to the translation worklist or translate them from
the spreadsheet. The explanatory `info_dlc_note` and `info_dlc_none` messages
remain translatable because they are prose, not names.
