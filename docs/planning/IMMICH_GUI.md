# TapoVault GUI redesign — Immich-inspired

Status: implemented as a visual/interaction layer over the existing
per-camera API. Design inspiration only: no Immich code, assets, logo or
fonts are copied (Immich is AGPL-licensed); TapoVault keeps its own SVG
icons and system font stack.

## Design principles borrowed from Immich

1. **Media first, chrome second** — near-black background (`#0a0a0a`),
   media tiles run edge-to-edge, UI controls stay quiet until hover.
2. **72 px icon rail** on desktop (logo on top, account/system actions at
   the bottom), bottom navigation bar on phones — same destinations,
   no layout shift in routes.
3. **Timeline of media** — recordings and snapshots are grouped by day
   with sticky date headers, dense justified tiles, a range slider for
   tile density (Immich's timeline zoom), and a day scrubber kept above
   the grid.
4. **Asset viewer** — clicking a recording or snapshot opens a fullscreen
   black viewer (back, title, download/delete/info actions, prev/next,
   keyboard Esc/←/→), instead of embedding playback in another page.
5. **Selection model** — hover checkboxes on tiles; selecting reveals a
   floating action bar (count, download, delete, clear), like Immich's
   multi-select.
6. **Global search pill** in the top bar filters the current media grid
   (filename, time, path) without a backend change.

## Screen mapping

| Immich | TapoVault | Notes |
|---|---|---|
| Photos / Timeline | Playback (recordings) | grouped by day, zoom slider, multi-select |
| Asset viewer | fullscreen viewer overlay | video or JPEG, details panel, prev/next |
| Albums / Memories | Home dashboard + Cameras | live camera tiles act as album covers |
| Search | top-bar search pill | client-side filter over loaded media |
| Sharing / Partners | Sharing tab | view/record/manage per camera |
| Admin / Settings | Users + System tabs | same endpoints, flatter cards |

Live view keeps its stage + PTZ pad, restyled as an immersive black
viewer with a floating transport pill.

## Tokens

- Background `#0a0a0a`, panels `#171717`, raised `#212121`, borders `#262626`
- Text `#e5e7eb`, muted `#a1a1aa`
- Accent (dark-mode primary, as in Immich) `#accbfa`; deep indigo `#4250af`
  reserved for primary filled buttons on light surfaces
- Radius: tiles 4–8 px, cards 12 px, controls pill/10 px
- Type: system stack (no bundled font), headings 600 weight

## Non-goals

- No backend/API changes for this redesign (search/selection/viewer are
  client-side over existing endpoints).
- No Immich branding, logo, fonts or code.
- No virtualized scrolling rewrite: grids render at most a few hundred
  tiles for a single selected camera; revisit if libraries grow large.
