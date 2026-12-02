# Service world (`dmx-service`)

## What is in the index

Call `world_map` (this connector) for what this world holds, where, and what it lacks. The
essentials for searching:

- The after-sales (service) department's share: machine documentation and spare-parts pictures,
  modernisation (retrofit) offers and projects, spare parts, parts kits and client parts lists,
  helpline and training material, the department's directives and management files.
- Each hit shows its **category** = the first folder: `Documentation`, `Modernisations`, `Parts`,
  `Support Technique`, `Directives`, `Management`, `Shared`, `Transfert`; its **section** = the folder
  below it (`Offres`, `Projets`, `Installed base`, `Archives`, `Kits de pièces`, `Helpline`,
  `Formations`...); and its **language** when the file name carries a `_FR` / `_DE` / `_EN` tag.

## Filters

- `category="Parts"` for spare parts and kits; `category="Modernisations"` with `section="Offres"`
  for retrofit offers, `section="Projets"` for retrofit projects.
- `category="Support Technique"` with `section="Helpline"` for past support cases,
  `section="Formations"` for trainings.
- `language="fr"` (or `"de"`, `"en"`) only when the user's language matters; most files carry no
  tag, so repeat without it when results are thin.
- `mode="keyword"` for part numbers, codes and client names.

## Other worlds

- The standard manual is in Documentation; each project's own folders (and its customised manual)
  are in Projects. Say so when the question belongs there.

## Example

Question: « Quelles modernisations avons-nous proposées pour des Paloma, et à quel prix ? »

1. `search "modernisation Paloma retrofit" category="Modernisations" section="Offres"`;
   `search "Paloma upgrade commande" category="Modernisations" mode="keyword"`.
2. Read the best offers with `read_document`; note client, date, scope and price as printed.
3. Answer with a list per offer, citing path and page; say which offers were not found or not read.
