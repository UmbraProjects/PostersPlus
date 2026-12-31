# URL reference

What goes in a poster URL, and how the overlays behind it decide what to show. You don't need any of this to get started: the configurator builds the URL for you. It's here for when you want to hand-edit one or understand why a poster looks the way it does.

- [Poster URLs](#poster-urls) · [Client templates](#client-templates) · [Without a TMDB key](#without-a-tmdb-key)
- [Landscape posters](#landscape-posters) · [Logo endpoint](#logo-endpoint) · [Anime IDs](#anime-ids-anilist--kitsu) · [Operator endpoints](#operator-endpoints)
- [Award sashes](#award-sashes) · [Ratings](#ratings) · [Poster translations](#poster-translations)

Server settings are in [CONFIGURATION.md](CONFIGURATION.md).

---

## Poster URLs

Posters are served at `/poster` with parameters controlling every aspect of rendering:

```
https://yourdomain.com/poster?tmdb_id={tmdb_id}&type={type}
```

Either id identifies the title — `tmdb_id`, `imdb_id`, or a `tt…` or `tmdb:…` value in `stremio_id` — and sending both is best. AIOMetadata's Up Next, Resume and Unwatched row ids (`upnext_tt0121955_trakt123`, `mdblist_upnext_tmdb:2190_S1E1`, `unwatched_tt0121955`…) are unwrapped to the show's id first. Any other id that isn't recognised but carries exactly one IMDb id as a whole segment — another addon's own scheme like `had:episode:tt13491734:6:6`, or a Stremio episode id like `tt0121955:1:2` — renders that title. `tmdb_id` selects the artwork and the metadata directly. An `imdb_id` on its own is resolved to a TMDB id first (TMDB's `/find`, persisted so it costs one call per title ever), and the request then renders exactly as if the client had sent both; if TMDB says the IMDb id is a series rather than a movie, TMDB's type wins. `imdb_id` alongside `tmdb_id` is optional enrichment — send it if your client has one reliably (the Plex and Jellyfin sync scripts do) and it keys the rating cache by IMDb id, sharing that row with every other client. Neither id should be *required* in a template. A required placeholder with no value makes the resolver discard the entire URL, so the title gets no poster at all — and both ids hit that: TMDB has no IMDb link for some titles, and a client's catalogue often has no TMDB id for one (Nuvio's frequently doesn't). Since either id renders on its own, the optional `{name?}` form is the right one for both on the clients that implement it: an id that resolves to empty is simply not sent. The configurator emits exactly that for those clients.

### Client templates

Which placeholders a URL may use is a fact about the client that resolves them, not a preference, so the configurator's **Copy config** button picks the shape for you:

There are only two shapes of identity behind the list:

| Client | Identity parameters |
|---|---|
| AIOMetadata, Nuvio, Bingecat, Xperience | `tmdb_id={tmdb_id?}&imdb_id={imdb_id?}&stremio_id={id}&type={type}&shape={shape}` |
| Discover+ | `tmdb_id={tmdb_id}&type={type}` |

AIOMetadata, Nuvio, Bingecat and Xperience all resolve Nuvio's placeholder set, optional `{name?}` form and `{shape}` included, so they share one URL, which carries the TMDB and MDBList keys typed into the configurator as literals. Discover+ accepts a `{name?}` URL but then serves nothing for it, so it gets the short form; once it gains the form every client shares a single URL.

`shape={shape}` is filled with the shape the catalogue asked for. One URL then covers the portrait slot, the 16:9 slot and the Continue Watching backdrop, where Discover+ needs the landscape URL copied separately from the landscape view. The placeholder's presence is the switch — without it Nuvio replaces only portrait posters and leaves the other shapes with their own art — so **Copy config** emits it and the landscape choices ride along whichever way the preview is pointing. The settings the configurator keeps per shape travel twice on it — the portrait value under the plain name, the landscape one as `landscape_<name>` — so each layout renders with its own; the URL is the same whichever view you copy it from, and any value a render would pick anyway is left out.

Left-click copies the shared URL, or the Discover+ one if that is what you last picked from the menu; right-click opens the menu (Default, Discover+ and Share settings), as does a press-and-hold on touch. The choice is remembered per browser and is not part of the saved configuration, so an imported or shared config URL never carries someone else's client with it.

**Share settings** emits the Default client's identity and shape placeholders, with no API keys, access key or selected title. It uses the operator's explicit `PUBLIC_SHARE_ORIGIN`, or `https://postersplus.cc` when unset or invalid. Direct use in a supported client sends requests to that public server and uses its configuration and resources. Discover+ users should import the settings and copy the Discover+ template instead. The `share=1` marker requests settings-only import; it does not affect rendering or composite cache keys and is removed from saved presets. Unmarked poster URLs retain normal import behavior, and old `https://share.postersplus.invalid` links still import. Import always keeps the local instance's domain, regardless of the source URL.

Required is the right form for the short template: `tmdb_id` is the only id those clients can send, so a title they have no TMDB id for has nothing to render from, and nulling the URL leaves the client's own poster in place. Nothing visible is lost by its missing `imdb_id` — `tmdb_id` identifies the title and the server reads the IMDb id back out of TMDB's metadata for the enrichment that needs one, though sending a concrete `imdb_id` does key the rating cache by IMDb id, sharing that row with every other client.

A build that doesn't understand `{name?}` leaves the placeholder in the URL verbatim; a literal `{tmdb_id?}` or `{imdb_id?}` is read as "no id" and the request renders from whatever else it carries, so that degrades to the same place rather than to a 400.

For a title with no IMDb id anywhere, TMDB artwork, logos, MDBList ratings, awards, sashes, genres and release status all work normally. Only the IMDb-keyed extras are unavailable: Metahub logo fallback, digital-release detection, and automatic stream-quality badges (an explicit `quality=` still works, which is why the Plex and Jellyfin sync scripts keep full badges either way).

### Without a TMDB key

A TMDB key is still the recommended setup — it is where textless posters, poster/logo language selection, the TMDB-keyed sashes (trending, release status) and TMDB's own rating come from. But an instance with no key on the server and none on the request can still render any title it has an IMDb id for, from Stremio's Cinemeta catalogue (`CINEMETA_ENABLED`, on by default): its Metahub background is cropped to portrait with the logo composited on top, exactly like a TMDB backdrop; `textless=false` serves its official one-sheet; landscape uses the background as shot. Title, year, genre, runtime, status, dates, episodes, cast and director come from the same document, so the genre canvas, the info sash, the director/cast sashes, movie release status (from Cinemeta's theatrical and disc dates and MDBList's digital date), the TV lifecycle and structure sashes (Airing / Ended / Cancelled, Mini Series, Binge Ready, New Season, Returning) and the Globe / Emmy / festival top-prize sashes (keyed on the TMDB id Cinemeta carries) all work; MDBList ratings, awards, keywords and quality badges are IMDb-keyed and unaffected. What a missing key does cost: no TMDB key loses the studio sash and the foreign-language sash, and without MDBList as well a movie's digital release is assumed after `CINEMA_ASSUMED_DIGITAL_DAYS` (60) unless the movieleaks feed has seen it sooner; no MDBList key loses the Oscar, cult, true-story and Metacritic sashes, the age rating, and the score unless `imdb_rating_source` / `tmdb_rating_source` supply one. Cinemeta also carries TMDB's id for most titles, which is what resolves an `imdb_id`-only request without a key. The configurator's search works without a key too: it searches Cinemeta's catalogue, picks titles by IMDb id, resolves the TMDB id from Cinemeta on selection, and previews from the IMDb id alone when there is none. A verbatim `{tmdb_id}` / `{tmdb_id?}` placeholder on a request is read as "no TMDB id", like the `imdb_id` one, so a client that has no TMDB id for a title and sends its IMDb id still renders.

The same path is taken when a key *is* configured but TMDB has no record for the IMDb id, and Cinemeta's art is tried as a last tier before the genre canvas when TMDB knows a title but has no artwork. A `tmdb_id`-only request without a key cannot be served — Cinemeta is IMDb-keyed — and is refused with a 400 saying so. The configurator's search and preview still need a TMDB key.

Append `&debug=1` to any poster URL to receive a JSON response with all computed metadata (score, genre, sash label, quality tokens, award data, matched cast/directors) instead of rendering the image. Useful for diagnosing unexpected sashes or missing ratings.

Append `&nocache=1` (requires `ACCESS_KEY` to be set and valid) to force a fresh render of a single title, bypassing the composite cache read and re-caching the result. Lets you refresh one poster without flushing the whole cache.

### Landscape posters

Pass `shape=landscape` for the dedicated 16:9 renderer:

```
https://yourdomain.com/poster?tmdb_id={tmdb_id}&type={type}&shape=landscape
```

`shape` also accepts `poster` as a synonym for `portrait`, which is the word Nuvio's `{shape}` placeholder substitutes; an absent, unrecognised or unsubstituted value renders portrait, and all of those spellings share one cached composite. The one value that is refused is `square`: there is no square renderer, and coercing it would push a 2:3 poster into a 1:1 tile, so it answers `400` and Nuvio's fallback keeps the addon's own artwork for those items.

Landscape mode uses backdrop artwork, keeps the top corners clear for client overlays, and combines the genre, year, rating, sash, and age rating into one bottom information band. Typography, spacing, and overlays are sized relative to the canvas height for consistent proportions.

Optional parameters control the landscape-specific choices:

- `landscape_art=textless|original` selects a language-neutral backdrop with a composited logo (the default) or the highest-ranked language-tagged backdrop with its own title treatment.
- `badge_pos=top_left|top_right|bottom_left|bottom_right|logo` places the info badge in a corner or with the composited logo (above it in the bottom row, below it at the top). A badge that would land on the logo or the info line moves off it, away from its edge.
- Landscape defaults differ from portrait for the shared vignette settings: a bare `shape=landscape` URL renders with `vignette_poster_color_bottom=true`, two-tone on, local blending off, saturation 2.0, lightness 1.3, blur 1.0 and `landscape_color_link=badge_follows_vignette`. Pass any of them explicitly to override.
- `landscape_badge_scale=0.5–2.5` scales the info badge (type and padding together); `1.0` is the tuned size.
- The info badge's other Badge Settings, after a portrait's Notch Settings, each left at its default when absent: `landscape_badge_width=0.5–2.0` (padding either side of the label), `landscape_badge_height=0.5–2.0` (the badge's height around the label), `landscape_badge_font=0.5–1.5` (the label's size inside it), `landscape_badge_glass_opacity=0–1` (default `0.86`) and `landscape_badge_saturation=0–2` for the Frosted Glass style, `landscape_badge_opacity=0–1` (default `0.90`) for the dark styles' body, and `landscape_badge_x` / `landscape_badge_y` (default `0`), which move the badge in from the side it sits on and away from its top or bottom edge as a share of the width / height (below zero pulls it towards the edge). Top graphic badge rows follow the badge's vertical position, and frosted graphic badges (quality chips, cinema disc) take the glass opacity and saturation. Landscape's own: the portrait `sash_badge_*` settings never apply to it.
- `landscape_info_scale=0.5–2.0` scales the `Genre • Year • Score` line in the bottom-right corner; `1.0` is the tuned size. It grows up and to the left, and drops the genre first if it would reach the logo.
- `landscape_logo_pos` (default `left`) moves the logo, or the title standing in for one. `left`, `center` and `right` keep it in the bottom row: the `Genre • Year • Score` line takes the other side, or sits centred under a centred logo, which stands on it. `top_left`, `top_center` and `top_right` hang it from the top, a little smaller, and leave the bottom row to the `Genre • Year • Score` line on the logo's side. A corner badge (`badge_pos=top_left` / `top_right`) that the top logo is in the way of moves down under it. `badge_pos=logo` follows the logo: above it in the bottom row, below it at the top.
- `landscape_info_pos` places the `Genre • Year • Score` line: `auto` (the default) puts it against the logo as described above, and `bottom_left`, `bottom_center`, `bottom_right`, `top_left`, `top_center` and `top_right` give it a spot of its own. In the logo's own spot the two stack: the logo stands on the line in the bottom row, and the line hangs under the logo at the top. Beside a logo in the same row, the line drops its genre, then its year, rather than run into it.
- `landscape_top_gradient` and `landscape_bottom_gradient` (`off|low|medium|high|custom`) set the two bands' strength as `top_gradient` / `bottom_gradient` do on a portrait, at depths tuned for 16:9; `custom` takes `landscape_top_gradient_height` / `_opacity` (and the `bottom` pair) as the portrait does. The bottom defaults to `high`, the band the layout was designed with, and the top to `off`. `landscape_vignette_poster_color_top` (default `true`) tints the top band from the poster, like `vignette_poster_color_bottom` for the bottom one; off, it is black. `landscape_top_vignette_sash_only=true` draws the top band only when the sash badge is shown. Unlike the settings below, these are read from the `landscape_` names alone: a portrait `top_gradient` on a `shape={shape}` URL never reaches the landscape. The older `landscape_vignette_top=true` still works and means `landscape_top_gradient=high`, tinted.
- `landscape_badge_display_mode=7` turns on Graphic Badges for landscape, with its own groups `landscape_badge_group1`–`4` (each falls back to the plain `badge_group1`–`4`, then the default). Off by default, and the portrait's `badge_display_mode` never turns it on, so one `shape={shape}` URL can have badges on one layout and not the other. The top rows sit on the info badge's line, and `chip` takes the top corner that badge leaves free. Every row moves away from its corner until it clears what is already drawn. No other badge mode draws on landscape.
- `landscape_score_out_of_10=true` prints that line's score out of 10 with one decimal (`8.7`, `8.0`), and `10` for a perfect score. Off by default (`87`).
- `landscape_rating_separator=bullet|pip|star|bullet_star|pip_star` (default `bullet`) is the separator in front of that line's score, as `minimalist_rating_separator` (which takes the same values, default `star`) is on a portrait: `pip` draws the portrait's bar (`Genre • Year | 87`), `star` labels the score as Clean mode does (`Genre • Year ★ 87`), `bullet_star` does both with a bullet (`Genre • Year • ★ 87`), and `pip_star` does both with a bar (`Genre • Year | ★ 87`). With rating badges the star goes: `star` and `bullet_star` draw a bullet, `pip_star` a bar. The older `landscape_score_star=true` still works and means `star`.
- `landscape_separator=bullet|pip` (default `bullet`) is the separator between the line's other fields, genre and year, as `minimalist_separator` is on a portrait: `pip` draws the bar (`Genre | Year • 87`). The one in front of the score stays `landscape_rating_separator`'s.
- `landscape_info_center=true` centres the whole `Genre • Year • Score` line, rating badges included, on the poster in its row (the row `landscape_info_pos` gives it, the bottom one under `auto`), as a portrait's Minimalist `minimalist_center` centres it under the logo. A side logo in the bottom row that would meet it stands above the line's row instead (a narrower one stays on the baseline), where `landscape_info_pos=bottom_center` moves the line into the middle of the room beside the logo; a top-row line pushes aside from a top logo only as far as it must. Off by default.
- `landscape_rating_mode=line|rating_bar|bar` (default `line`) is the landscape Display Mode. `line` is the `Genre • Year • Score` line. `rating_bar` keeps the line, score included, and also draws the score as a bar along the bottom edge, flush left and as long as the score, as the portrait Rating Bar does; `hide_rating` takes only the line's score, the bar staying (pick `line` to drop the bar), while a score `hide_unreleased_rating` withholds takes the bar too. `bar` draws the portrait's Bar mode (`rating_display_mode=4`) across the bottom in place of the line (its height scaled up for the shorter canvas), with rating badges from `landscape_rating_badges`; the logo and a bottom badge stand on it. Their settings are landscape's own, read only from the `landscape_`-prefixed names so a portrait's Rating Bar or Bar doesn't restyle them: the Rating Bar's palette and glow (`landscape_score_color_mode`, `landscape_score_custom_palette`, `landscape_score_glow_threshold`, `_blur`, `_alpha`, `_color`; the blur counts in half bar heights here) and the Bar's (`landscape_bar_style`, `_accent`, `_append`, `_score_out_of_10`, `_height_ratio`, `_font_size_ratio`, `_frost_opacity`, `_frost_saturation`). `landscape_frost_reference` falls back to `frost_reference`.
- `landscape_art_source_movie`, `landscape_art_source_tv` and `landscape_art_source_anime` (each `tmdb|tvdb|fanart|cinemeta`, default `tmdb`) pick the backdrop source for films, series and anime (Japanese animation, or a title requested by an anime id) separately; the older `landscape_art_source` sets all three, and a per-type value beats it. `cinemeta` is Metahub's background, which never carries the title, so it is read with `landscape_art=textless` only (as `tmdb` with `original`) and needs `CINEMETA_ENABLED`. `tvdb` takes the backdrop from TVDB: with `landscape_art=textless` its best background with no language (TVDB's clean art), with `original` its best background in the request's language order, passing over ones TVDB marks as carrying no text. `fanart` takes fanart.tv's most-liked background (clean art) for textless, and for original its most-liked thumb (16:9 key art with the title on) in the request's language order; `fanart_anime` (on the older single parameter) does that for anime only and keeps TMDB's backdrop for everything else. Titles the source has nothing for keep TMDB's backdrop. `tvdb` is offered when the operator turns on `TVDB_POSTER_SOURCE`, the fanart values with `FANART_POSTERS`, and each is read as `tmdb` otherwise.
- `landscape_anime_provider_art` (`provider|kitsu`, default `provider`) is landscape's Anime Provider Source, for a title requested by an AniList, Kitsu or MAL id that has a TMDB counterpart: `provider` keeps the TMDB backdrop (by `landscape_art_source_anime`), `kitsu` uses the entry's own Kitsu cover (an AniList entry's through the id mapping) when a 16:9 cut of it needs little upscaling and it carries no lettering, with the logo on top, and otherwise keeps the backdrop. The portrait `anime_provider_art` isn't read for landscape.
- `landscape_poster_pick` (`top|random`, default `top`) is landscape's pick: `random` takes one of the source's top five backdrops (TMDB's, TVDB's or fanart.tv's), fixed until the poster re-renders. Needs the operator's `RANDOM_POSTERS`; the portrait `poster_pick` isn't read for landscape.
- `landscape_poster_crop=true` cuts the poster to 16:9 for a title with no backdrop from any source, with the logo on top, instead of drawing the genre canvas. The cut takes the poster's full width and is centred on its faces where it has any, else on its upper part, where the title usually isn't. For an anime title it is preferred to the provider's banner, a 16:9 cut of which is a close-up. Off by default.
- `landscape_greyscale=true` greyscales the art while a film is still in cinemas or not out yet, as `cinema_greyscale` does on a portrait, but without needing the release-status sash. The bands go black, the colour they keep on a greyscaled portrait. `cinema_greyscale_skip_if_available` applies, and so does `greyscale_no_quality` on a landscape that shows quality.
- `greyscale_logo=true` (portrait) and `landscape_greyscale_logo=true` (landscape) grey the title logo on an unavailable title, on the same triggers as the art (in cinemas or production, `cinema_greyscale_skip_if_available` applying, or `greyscale_no_quality`), whether or not the art switch is on: alone it greys just the logo over colour art. On a portrait it needs the release-status sash, as `cinema_greyscale` does. Off by default.
- `greyscale_rating=true` (portrait) and `landscape_greyscale_rating=true` (landscape) grey the rating on the same triggers: the Rating Bar and its glow, a palette-coloured score, rating badges and the Bar. With the art and logo switches on too, the whole poster is grey: the sash or notch (landscape's badge) and the trending rank mark go grey with them. Each pixel greys as far as the rating changed it, so over colour art a glow's soft tail keeps most of the art's colour. Off by default.
- `landscape_badge_style=glass|black|silver|gold` (default `glass`, the frosted pill) draws the info badge in one of the portrait notch's dark styles: a near-black pill, or a dark one with a silver or gold rim. `landscape_badge_text_color=RRGGBB` sets the dark pills' label colour.
- `landscape_badge_shape=pill|chip` (default `pill`) sets the info badge's outline: `chip` is the portrait side chip's rounded rectangle in place of the pill's round ends. `landscape_badge_case=auto|upper|mixed` (default `auto`) sets its label in capitals or in the label's own case (`Oscar Winner`); `auto` gives the pill capitals and the chip mixed case, as the portrait chip has it.
- `landscape_trending_style=sash|number|ribbon` (default `sash`, the `#N Today` badge) draws a trending rank as the portrait's numeral or ribbon, and the badge moves on to the next label. The mark has its own settings, read from these names alone and never from the portrait's: `landscape_trending_side=left|right`, `landscape_trending_scale`, `landscape_trending_sash=keep|hide|opposite` (`keep` moves the badge clear of the mark, `opposite` moves a top-corner badge to the other top corner), and for the ribbon `landscape_trending_ribbon_style`, `landscape_trending_frost_opacity`, `landscape_trending_frost_saturation`, `landscape_trending_label`, `landscape_trending_corner` and `landscape_sash_text_color=RRGGBB` (the ribbon's text, which the portrait's `sash_text_color` never colours here). The numeral stands in the badge's column, on its top line; the ribbon hangs from the top edge. A top-row logo or info line on the mark's side hangs below it.
- `landscape_winner_star=true` puts a ★ in front of an award winner's badge label, as `sash_winner_star` does on a portrait.
- `landscape_logo_scale=0.5–1.5` (default `1.0`) scales the box the logo, or the title standing in for one, is fitted to.
- `landscape_rating_badges=true` shows the `rating_badges` sites' own scores, each behind its logo, in place of the score on the info line, with `landscape_rating_badge_max`, `landscape_rating_badge_scale`, `landscape_rating_badge_style` (each falling back to the portrait's plain name) and the per-kind sites as on a portrait (`landscape_score_out_of_10` sets the P+ scale's form). Short of room the genre drops first, then the year, then badges from the end. `landscape_rating_badge_list=` gives landscape its own sites, spelled as `rating_badges` is (kinds included), in place of the portrait's: a `{shape}` URL can then show different sites on each layout. Absent, landscape uses `rating_badges`; present but empty, it shows none.
- `landscape_color_link=off|badge_follows_vignette|vignette_follows_badge` links the colour of the info badge and a tinted band: the badge takes the band's colour, or the band takes the whole-frame colour the badge uses. Only the hue is shared — the band still darkens it, the badge still lifts it for legibility.
- `landscape_<name>` sets a landscape-only value for a setting both shapes read: `vignette_poster_color_bottom`, `vignette_color_ramp`, `vignette_color_local`, `vignette_color_style`, `vignette_color_saturation`, `vignette_color_lightness`, `vignette_color_blur`, `hide_genre`, `hide_year`, `hide_rating`, `textless`, `sash_mode`, `sash_priority`, `meta_order`, `rating_badge_max`, `rating_badge_scale`, `rating_badge_style`, and the graphic badges' `badge_quality_style`, `badge_cert_style`, `badge_logo_style`, `badge_cinema_style` and `badge_logo_scale`. A landscape render reads `landscape_<name>`, then `<name>`, then its own default, and a portrait render never reads it — which is what lets one `shape={shape}` URL give each layout different values.

The configurator previews both shapes: the landscape button in the preview header switches the live preview to the 16:9 render, shows the landscape choices in the tabs the portrait ones live in: Logo (art and its source, textless, logo position and size), Rating (the info line's size, score out of 10, star, rating badges, and the Hide switches), Sash → Badge (position, size, colour link, style, winner star, greyscale) and Extras (Graphic Badges), and makes **Copy config** copy the landscape URL, so a client with a landscape slot can be given the same settings as the portrait one. (Only Discover+ needs it — the shared URL carries `shape={shape}` and is already both, so there is no separate landscape copy to take.) The landscape URL carries only the settings the landscape renderer reads (identity, language, sash priority and release-status filters, weights, Hide Genre, Hide Year, Hide Rating, Textless, and the bottom vignette colour with its sliders). Portrait-only controls are hidden while it is showing, and the Extras tab offers just Graphic Badges (on or off), with its own groups for landscape. Your portrait settings are kept — switching back restores them.

Landscape renders skip stream-quality fetching unless their Graphic Badges show a quality badge.

### Full-screen backdrops (`/backdrop`)

`/backdrop` serves clean, full-screen 16:9 hero artwork with no overlays, ratings, badges, OCR, or quality lookups — reusing PostersPlus's backdrop source selection (TMDB, Fanart, TVDB, Cinemeta), anime season art, and operator overrides. It is disabled by default (`BACKDROP_MODE=off`) so public instances do not incur backdrop traffic or cache storage unless opted in.

- `delivery=redirect|resized|original` (defaults to `redirect` when `BACKDROP_MODE=redirect`, or proxied `resized`/`original` up to `MAX_BACKDROP_RESOLUTION` when `BACKDROP_MODE=proxy`):
  - `redirect`: HTTP 302 to TMDB (`w1280` when `resolution=1280`, else `original`) or the provider's HTTPS image URL — zero disk cache and zero image bandwidth. Operator-uploaded `custom:` files serve directly from local disk.
  - `resized` (requires `BACKDROP_MODE=proxy`): downscales the selected backdrop to `resolution` (preserving aspect ratio and EXIF orientation, never upscaling), clamped to `MAX_BACKDROP_RESOLUTION`.
  - `original` (requires `BACKDROP_MODE=proxy`): serves unresized source bytes when `MAX_BACKDROP_RESOLUTION=original`, otherwise downscales to `MAX_BACKDROP_RESOLUTION`.
- `resolution=1280|1920|2560|3840|original` sets the target width (also accepted as `width=`).
- `art=textless|original` (default `textless`), `source=tmdb|fanart|tvdb|cinemeta` (or `landscape_art_source_{movie|tv|anime}`), `pick=top|random`, `lang=` / `logo_language=`, `anime_provider_art=kitsu`, and `debug=1` are supported alongside standard title identity params (`tmdb_id`, `imdb_id`, `stremio_id`, `anilist_id`, `kitsu_id`, `mal_id`, `type`, `access_key`, `tmdb_key`).
- **Nuvio `{shape}` delegation**: when `BACKDROP_MODE` is `off`, `/poster?shape=backdrop` returns `400` so Nuvio keeps the addon's own backdrop art. When `BACKDROP_MODE` is enabled (`redirect` or `proxy`), `/poster?shape=backdrop` forwards straight to `/backdrop` using the instance defaults (or explicit `backdrop_delivery=redirect|resized|original`, short `bdl`, and `backdrop_resolution`, short `bres`). Pass `backdrop_delivery=off` (`bdl=off`) to opt out per URL and keep the `400` fallback.

### Poster resolution

Portrait and landscape poster cards have independent resolution parameters so a single `shape={shape}` URL can configure both without colliding:

- **Portrait posters** (`resolution=`, short `res=`), always 2:3, capped by `MAX_POSTER_RESOLUTION` (default `500`):

| Resolution | Output dimensions | Artwork source |
|---|---:|---|
| `500` (default) | 500×750 | TMDB `w500` |
| `780` (`high`, `hd`) | 780×1170 | TMDB `w780` |
| `1000` | 1000×1500 | Original artwork |
| `1500` | 1500×2250 | Original artwork |
| `2000` | 2000×3000 | Original artwork |

- **Landscape posters** (`landscape_resolution=`, short `_res=`), always 16:9, capped by `MAX_LANDSCAPE_RESOLUTION` (default `1000`):

| Resolution | Output dimensions | Artwork source |
|---|---:|---|
| `1000` (default) | 1000×563 | TMDB `w1280` |
| `1280` | 1280×720 | TMDB `w1280` |
| `1500` | 1500×844 | Original artwork |
| `1920` | 1920×1080 | Original artwork |
| `2560` | 2560×1440 | Original artwork |
| `3000` | 3000×1688 | Original artwork |
| `3840` | 3840×2160 | Original artwork |

Fixed-pixel overlays and shadows scale with the canvas on both shapes. Requests above the configured server cap clamp to the largest allowed size. Each resolution is cached separately, and URLs without an explicit resolution keep their existing defaults (`500×750` portrait, `1000×563` landscape) and cached composites.

### Art gain, fade curve, logo punch, shadow and fit

Portrait settings for a cleaner logo-on-art look. Each one's default draws exactly what a URL without it draws.

| Setting | Range (default) | What it does |
|---|---|---|
| `art_gain` | 0.5–1 (1) | Multiplies the art's colour before anything is drawn on it, so the whole poster sits a little darker and the logo and labels lift off it. |
| `bottom_gradient_curve` | 0–4 (0) | The bottom band's fade, as 1 − (1 − t)^curve from its top edge (t = 0) to the poster's bottom (t = 1). Below 1 the darkening builds gently and keeps its depth for the bottom edge, so more art shows; above 1 it arrives sooner. Applies to the black and the tinted (`vignette_poster_color_bottom`) band alike. 0 keeps each band's own shape: the black band's ease-out, the tinted band's smoothstep. |
| `logo_punch` | 0–1 (0) | More saturation and contrast in the title logo itself. |
| `logo_shadow` | `off`, `soft`, `strong`, `wide` (`off`) | A dark shadow under a light logo or the drawn title. `soft` is the landscape logo's own shadow, `strong` adds a wider halo, `wide` is a broad soft pool cut from the logo's shape (0.3 of its height). Dark logos get none. |
| `logo_fit` | `box`, `optical` (`box`) | How the logo is sized and placed. `box`: by its bounding box. `optical`: by what you see — every logo gets the same optical size (how much solid ink it shows and how much room it takes), stacked logos may grow 35% taller than `logo_max_h_ratio` to match a wide one, the ink's centre goes on the centre line, and the ink's lowest row (bottom anchor) or centre sits on the logo line. Faint built-in glows and shadows don't count, so they can't pull a logo sideways or up. |

They act on title logos (not the text drawn when a title has no logo) and on portrait posters only.

### Trending lists

`trending_list` picks the trending lists a poster's rank comes from, as the Trending Catalogs Addon's **Configure** dialog writes it. It is comma-separated parts, one per list: `m` (movies), `t` (series), `a` (anime) and `f` (anime films), each `letter:source[.source…]`, `h:1` / `h:0` to leave titles not out at home yet off every list, or keep them, and `l:<language>[.<language>…]` to keep only titles of those original languages on the movie and series lists: `en`, `non-en` (every language but English), `ja`, `ko`, `es`, `fr`, `de`, `hi`. Ranks are numbered 1, 2, 3 after the cut. The first source of a part is the list the poster ranks on; the rest only add catalogs to the trending addon. `none` picks no catalog for that list, and its posters rank on the instance's own list. A part left out, or a source the instance doesn't offer, is the instance's choice, so `trending_list=m:imdb.tmdb,a:none,h:1` ranks movies on IMDb's list and leaves everything else as the instance has it.

Sources, where the instance offers them (`TRENDING_LIST_SOURCES`, and `/server-caps` lists them): `tmdb`, `tmdb_week`, `imdb`, `trakt`, `trakt_digital` (movies), `simkl`, `simkl_week`, `justwatch`, `rotten_tomatoes`, `tv_stats`, the US Top 10s `netflix`, `prime`, `apple_tv`, `disney`, `paramount` and `hbo_max`, and `shudder` (popular on Shudder in the US, by TMDB popularity) and `shudder_new` (the same, released or aired in the last two years); for anime `anilist`, `simkl`, `simkl_week` and `trakt`, and for anime films `anilist` and `trakt`. `server` is the instance's own `TRENDING_SOURCE_*` list, and `TRENDING_SOURCE_CHOICES` adds its own by name. Streaming Top 10 charts (the `flixpatrol` family) are `fp_<service>_<country>`, a FlixPatrol service slug and an ISO country code (`ww` for worldwide): `fp_hulu_us`, `fp_netflix_gb`, `fp_shudder_ca`. Movies and series take a service's own chart, or its titles of that kind from its overall chart; anime and anime films take Crunchyroll's. `/trending-top10` lists the ones there are.

The trending addon takes the same value as a path segment, `/trending/[<access key>/]tl-<trending_list>/[cfg-…/]manifest.json`. Each source picked is a catalog: the instance's own source has the list's plain id (`pp.trending.movie`, `pp.trending.series`, `pp.trending.anime`, `pp.trending.anime.movie`), any other the plain id and its source (`pp.trending.movie.imdb`). A catalog's own posters rank on that catalog's list.

An `sh-` segment makes catalogs' rows landscape, written like `trending_list` (`m` movies, `t` series, `a` anime, `f` anime movies): `sh-m:tmdb.imdb,t:tmdb` is the Movies catalogs from TMDB and IMDb and the Series one from TMDB, and a bare letter is every catalog of that list (`sh-m,t`): `/trending/[<access key>/][tl-…/]sh-m:tmdb/[cfg-…/]manifest.json`. Their items' `poster` is then 16:9 art with `posterShape: "landscape"`: the landscape render when the URL carries `cfg-` settings, otherwise the title's TMDB backdrop (AniList's banner for AniList rows), also sent as `background`. A title with no backdrop keeps its portrait poster.

### Short names

Every setting has a short name, and the configurator writes those: `vpcb=e0b84f` is `vignette_poster_color_bottom=e0b84f`, `_gs=1` is `landscape_greyscale=true` (a `landscape_` setting is `_` and its portrait twin's short name), and on/off settings are written `1`/`0`. It keeps a much-customised URL well inside the ~2000 characters some metadata clients cut URLs at, about 60% shorter than spelled out. The server reads either spelling, in any mix, as the same poster and the same cached copy, so URLs written before short names keep working. Where a URL has both spellings of one setting, the long one wins. Ids, keys and client placeholders (`tmdb_id`, `imdb_id`, `type`, `stremio_id`, `access_key`, `shape`...) keep their names.

<details><summary>Every short name</summary>

<!-- param-aliases:start (generated from param_aliases.py; tests/test_param_aliases.py checks it) -->
| Setting | Short name |
|---|---|
| `accent_bar_append_mode` | `abam` |
| `accent_bar_bottom_ratio` | `abbr` |
| `accent_bar_font_size_ratio` | `abfsr` |
| `accent_bar_style` | `abst` |
| `accent_bar_y_offset` | `abyo` |
| `airing_dates` | `ard` |
| `anime_foreign_sash` | `afs` |
| `anime_movie_weights` | `amw` |
| `anime_provider_art` | `apa` |
| `anime_tv_weights` | `atw` |
| `art_gain` | `ag` |
| `backdrop_delivery` | `bdl` |
| `backdrop_resolution` | `bres` |
| `badge_anchor_x` | `bax` |
| `badge_anchor_y` | `bay` |
| `badge_cert_country` | `bcc` |
| `badge_cert_style` | `bcts` |
| `badge_cinema_style` | `bcs` |
| `badge_display_mode` | `bdm` |
| `badge_gap` | `bg` |
| `badge_group1` | `bg1` |
| `badge_group2` | `bg2` |
| `badge_group3` | `bg3` |
| `badge_group4` | `bg4` |
| `badge_height` | `bh` |
| `badge_legacy_style` | `blst` |
| `badge_logo_scale` | `bls` |
| `badge_logo_style` | `blgs` |
| `badge_min_score` | `bms` |
| `badge_overflow` | `bof` |
| `badge_pos` | `bp` |
| `badge_quality_style` | `bqs` |
| `bar_accent` | `ba` |
| `bar_append` | `bap` |
| `bar_bottom_inset` | `bbi` |
| `bar_font_size_ratio` | `bfsr` |
| `bar_frost_opacity` | `bfo` |
| `bar_frost_saturation` | `bfs` |
| `bar_height_ratio` | `bhr` |
| `bar_score_out_of_10` | `bsoo10` |
| `bar_style` | `bs` |
| `bottom_gradient` | `bgr` |
| `bottom_gradient_curve` | `bgc` |
| `bottom_gradient_height` | `bgh` |
| `bottom_gradient_opacity` | `bgo` |
| `cinema_greyscale` | `cg` |
| `cinema_greyscale_skip_if_available` | `cgsia` |
| `cinema_greyscale_without_sash` | `cgws` |
| `combined_badge_stacked` | `cbs` |
| `fallback_bg_style` | `fbs` |
| `fallback_to_imdb` | `fti` |
| `frost_reference` | `fr` |
| `greyscale_logo` | `gl` |
| `greyscale_no_quality` | `gnq` |
| `greyscale_rating` | `grs` |
| `hide_genre` | `hg` |
| `hide_rating` | `hr` |
| `hide_unreleased_rating` | `hur` |
| `hide_year` | `hy` |
| `imdb_rating_source` | `irs` |
| `label_font` | `lf` |
| `label_language` | `lla` |
| `landscape_anime_provider_art` | `_apa` |
| `landscape_art` | `_art` |
| `landscape_art_source_anime` | `_asa` |
| `landscape_art_source_movie` | `_asm` |
| `landscape_art_source_tv` | `_ast` |
| `landscape_badge_case` | `_bc` |
| `landscape_badge_cert_style` | `_bcts` |
| `landscape_badge_cinema_style` | `_bcs` |
| `landscape_badge_display_mode` | `_bdm` |
| `landscape_badge_font` | `_bf` |
| `landscape_badge_glass_opacity` | `_bgop` |
| `landscape_badge_group1` | `_bg1` |
| `landscape_badge_group2` | `_bg2` |
| `landscape_badge_group3` | `_bg3` |
| `landscape_badge_group4` | `_bg4` |
| `landscape_badge_height` | `_bh` |
| `landscape_badge_logo_scale` | `_bls` |
| `landscape_badge_logo_style` | `_blgs` |
| `landscape_badge_opacity` | `_bo` |
| `landscape_badge_overflow` | `_bof` |
| `landscape_badge_pos` | `_bp` |
| `landscape_badge_quality_style` | `_bqs` |
| `landscape_badge_saturation` | `_bsa` |
| `landscape_badge_scale` | `_bs` |
| `landscape_badge_shape` | `_bsh` |
| `landscape_badge_style` | `_bst` |
| `landscape_badge_text_color` | `_btc` |
| `landscape_badge_width` | `_bw` |
| `landscape_badge_x` | `_bx` |
| `landscape_badge_y` | `_by` |
| `landscape_bar_accent` | `_ba` |
| `landscape_bar_append` | `_bap` |
| `landscape_bar_font_size_ratio` | `_bfsr` |
| `landscape_bar_frost_opacity` | `_bfo` |
| `landscape_bar_frost_saturation` | `_bfs` |
| `landscape_bar_height_ratio` | `_bhr` |
| `landscape_bar_score_out_of_10` | `_bsoo10` |
| `landscape_bar_style` | `_bars` |
| `landscape_bottom_gradient` | `_bgr` |
| `landscape_bottom_gradient_height` | `_bgh` |
| `landscape_bottom_gradient_opacity` | `_bgo` |
| `landscape_color_link` | `_cl` |
| `landscape_frost_reference` | `_fr` |
| `landscape_graphic_badges` | `_gb` |
| `landscape_greyscale` | `_gs` |
| `landscape_greyscale_logo` | `_gl` |
| `landscape_greyscale_rating` | `_grs` |
| `landscape_hide_genre` | `_hg` |
| `landscape_hide_rating` | `_hr` |
| `landscape_hide_year` | `_hy` |
| `landscape_info_center` | `_ic` |
| `landscape_info_pos` | `_ip` |
| `landscape_info_scale` | `_is` |
| `landscape_logo_pos` | `_lp` |
| `landscape_logo_scale` | `_ls` |
| `landscape_meta_order` | `_mo` |
| `landscape_poster_crop` | `_pc` |
| `landscape_poster_pick` | `_pp` |
| `landscape_rating_badge_list` | `_rbl` |
| `landscape_rating_badge_max` | `_rbm` |
| `landscape_rating_badge_scale` | `_rbs` |
| `landscape_rating_badge_spacing` | `_rbsp` |
| `landscape_rating_badge_style` | `_rbst` |
| `landscape_rating_badges` | `_rb` |
| `landscape_rating_mode` | `_rmo` |
| `landscape_rating_separator` | `_rs` |
| `landscape_resolution` | `_res` |
| `landscape_sash_mode` | `_sm` |
| `landscape_sash_priority` | `_sp` |
| `landscape_sash_text_color` | `_stc` |
| `landscape_score_color_mode` | `_scm` |
| `landscape_score_custom_palette` | `_scp` |
| `landscape_score_glow_alpha` | `_sga` |
| `landscape_score_glow_blur` | `_sgb` |
| `landscape_score_glow_color` | `_sgc` |
| `landscape_score_glow_threshold` | `_sgt` |
| `landscape_score_out_of_10` | `_soo10` |
| `landscape_separator` | `_sep` |
| `landscape_textless` | `_tx` |
| `landscape_top_gradient` | `_tg` |
| `landscape_top_gradient_height` | `_tgh` |
| `landscape_top_gradient_opacity` | `_tgo` |
| `landscape_top_vignette_sash_only` | `_tvso` |
| `landscape_trending_corner` | `_tc` |
| `landscape_trending_frost_opacity` | `_tfo` |
| `landscape_trending_frost_saturation` | `_tfs` |
| `landscape_trending_label` | `_tla` |
| `landscape_trending_ribbon_style` | `_trst` |
| `landscape_trending_sash` | `_ts` |
| `landscape_trending_scale` | `_tsc` |
| `landscape_trending_side` | `_tsi` |
| `landscape_trending_style` | `_tst` |
| `landscape_vignette_color_blur` | `_vcb` |
| `landscape_vignette_color_lightness` | `_vcli` |
| `landscape_vignette_color_local` | `_vcl` |
| `landscape_vignette_color_ramp` | `_vcr` |
| `landscape_vignette_color_saturation` | `_vcsa` |
| `landscape_vignette_color_style` | `_vcs` |
| `landscape_vignette_poster_color_bottom` | `_vpcb` |
| `landscape_vignette_poster_color_top` | `_vpct` |
| `landscape_width` | `_pw` |
| `landscape_winner_star` | `_ws` |
| `logo_bottom_anchor` | `lba` |
| `logo_bottom_ratio` | `lbr` |
| `logo_fit` | `lfit` |
| `logo_language` | `ll` |
| `logo_language_secondary` | `lls` |
| `logo_max_h_ratio` | `lmhr` |
| `logo_max_w_ratio` | `lmwr` |
| `logo_priority` | `lp` |
| `logo_punch` | `lpu` |
| `logo_shadow` | `lsh` |
| `meta_order` | `mo` |
| `minimalist_append_mode` | `mam` |
| `minimalist_center` | `mc` |
| `minimalist_mode_font_size_ratio` | `mmfsr` |
| `minimalist_mode_font_x_offset` | `mmfxo` |
| `minimalist_mode_font_y_offset` | `mmfyo` |
| `minimalist_rating_separator` | `mrs` |
| `minimalist_score_out_of_10` | `msoo10` |
| `minimalist_separator` | `ms` |
| `movie_weights` | `mw` |
| `muted` | `mu` |
| `notch_vignette_color` | `nvc` |
| `numeric_score_font_size_ratio` | `nsfsr` |
| `numeric_score_y_offset` | `nsyo` |
| `original_art_source` | `oas` |
| `original_labels` | `ol` |
| `poster_pick` | `pp` |
| `poster_source_anime` | `psa` |
| `poster_source_movie` | `psm` |
| `poster_source_tv` | `pst` |
| `poster_width` | `pw` |
| `primary_client` | `pc` |
| `quality_after_digital` | `qad` |
| `rating_badge_kinds` | `rbk` |
| `rating_badge_max` | `rbm` |
| `rating_badge_scale` | `rbs` |
| `rating_badge_spacing` | `rbsp` |
| `rating_badge_style` | `rbst` |
| `rating_badges` | `rb` |
| `rating_display_mode` | `rdm` |
| `rating_text_color` | `rtc` |
| `release_status_cinema_only` | `rsco` |
| `release_status_dates` | `rsd` |
| `resolution` | `res` |
| `sash_badge` | `sb` |
| `sash_badge_font_ratio` | `sbfr` |
| `sash_badge_frost_opacity` | `sbfo` |
| `sash_badge_frost_saturation` | `sbfs` |
| `sash_badge_inset` | `sbi` |
| `sash_badge_opacity` | `sbo` |
| `sash_badge_pad` | `sbp` |
| `sash_badge_pos` | `sbpo` |
| `sash_badge_size_h` | `sbsh` |
| `sash_badge_size_w` | `sbsw` |
| `sash_badge_style` | `sbs` |
| `sash_chip_x` | `scx` |
| `sash_chip_y` | `scy` |
| `sash_edge_y` | `sey` |
| `sash_height_ratio` | `shr` |
| `sash_length_ratio` | `slr` |
| `sash_mode` | `sm` |
| `sash_poster_color` | `spc` |
| `sash_priority` | `sp` |
| `sash_side` | `ss` |
| `sash_text_color` | `stc` |
| `sash_winner_star` | `sws` |
| `score_color_mode` | `scm` |
| `score_custom_palette` | `scp` |
| `score_glow_alpha` | `sga` |
| `score_glow_blur` | `sgb` |
| `score_glow_color` | `sgc` |
| `score_glow_threshold` | `sgt` |
| `score_out_of_10` | `soo10` |
| `show_award_sash` | `sas` |
| `show_quality_badges` | `sqb` |
| `textless` | `tx` |
| `tmdb_rating_source` | `trs` |
| `top_gradient` | `tg` |
| `top_gradient_height` | `tgh` |
| `top_gradient_opacity` | `tgo` |
| `top_vignette_sash_only` | `tvso` |
| `trending_align` | `ta` |
| `trending_corner` | `tc` |
| `trending_frost_opacity` | `tfo` |
| `trending_frost_saturation` | `tfs` |
| `trending_label` | `tla` |
| `trending_list` | `tl` |
| `trending_ribbon_style` | `trst` |
| `trending_sash` | `ts` |
| `trending_scale` | `tsc` |
| `trending_side` | `tsi` |
| `trending_style` | `tst` |
| `tv_weights` | `tw` |
| `use_original_art` | `uoa` |
| `vignette_color_blur` | `vcb` |
| `vignette_color_lightness` | `vcli` |
| `vignette_color_local` | `vcl` |
| `vignette_color_ramp` | `vcr` |
| `vignette_color_saturation` | `vcsa` |
| `vignette_color_style` | `vcs` |
| `vignette_poster_color_bottom` | `vpcb` |
| `vignette_poster_color_top` | `vpct` |
| `wait_for_quality` | `wfq` |
<!-- param-aliases:end -->

</details>

Inside the four rating-weight lists (`mw`, `tw`, `amw`, `atw`) each source has a short code too, and a weight may drop its leading zero: `mw=lb:.8,rt:.2` is `movie_weights=letterboxd:0.80,tomatoes:0.20`. Generated URLs also leave `:` and `,` unescaped, which is legal in a query. The full spelling still works.

<details><summary>Every rating source code</summary>

<!-- weight-sources:start (generated from param_aliases.py; tests/test_param_aliases.py checks it) -->
| Source | Code |
|---|---|
| `letterboxd` | `lb` |
| `trakt` | `tk` |
| `tomatoes` | `rt` |
| `popcorn` | `pc` |
| `imdb` | `im` |
| `metacritic` | `mc` |
| `metacriticuser` | `mu` |
| `tmdb` | `tm` |
| `rogerebert` | `re` |
| `myanimelist` | `mal` |
| `anilist` | `al` |
| `kitsu` | `ki` |
<!-- weight-sources:end -->

</details>

### Logo endpoint

`/logo` returns the best available title logo as its original PNG, using the same cached TMDB/Metahub selection chain as poster rendering:

```
https://yourdomain.com/logo?tmdb_id={tmdb_id}&type={type}&lang=en
```

Either id identifies the title, as on `/poster`. With both, `imdb_id` enables the Metahub fallback when TMDB metadata cannot supply one; without a TMDB key, Metahub is the only logo source. `access_key` and `tmdb_key` follow the same rules as `/poster`.

### Anime IDs (AniList / Kitsu / MyAnimeList)

Advanced metadata providers such as AIOMetadata can pass an anime-native id instead of `tmdb_id`/`imdb_id`, in which case the cover art, title, genres, air dates, status and community score all come from that provider:

```
https://yourdomain.com/poster?anilist_id={anilist_id}&type=series
https://yourdomain.com/poster?kitsu_id={kitsu_id}&type=series
```

A **MyAnimeList** id works too — `mal_id={mal_id}`, or `mal:1535` in `stremio_id` — but MAL's API needs auth, so it is never the art source: PostersPlus looks it up in the community mapping ([Fribb's anime-lists](https://github.com/Fribb/anime-lists), the same one AIOMetadata uses) and renders the Kitsu entry it maps to, or the AniList one when there's no Kitsu id. A MAL id the list doesn't know renders like any non-anime id. This needs `ANIME_ID_MAP_ENABLED` (on by default). When a Kitsu or AniList id is sent too, that one wins.

If your client can't supply one of these ids, don't use these parameters — simpler providers group anime under TV series with `tmdb_id`/`imdb_id` and keep working exactly as before. Both bare (`12345`) and Stremio-prefixed (`kitsu:12345`) forms are accepted. When both params are supplied, AniList wins.

There is nothing to switch on: the configurator's [client templates](#client-templates) append the placeholder for the clients that can resolve an anime id and leave it off for the ones that can't.

```
?tmdb_id={tmdb_id?}&imdb_id={imdb_id?}&stremio_id={id}&type={type}
```

`{id}` is the raw Stremio / Nuvio meta id — `kitsu:7442` for a Kitsu-catalogue anime, `mal:1535` for a MyAnimeList one, `tt0903747` or `tmdb:1396` otherwise. PostersPlus reads the namespace off it and ignores anything that isn't an anime id, so the same URL serves your whole library. When it holds an IMDb id, that is also used as the title's identity, which shares its rating cache row with clients that send `imdb_id` directly.

Why `{id}` rather than `{kitsu_id}`: the per-namespace placeholder is empty for every live-action title, and an empty *required* placeholder makes the resolver abandon the whole URL — so it would have to be the optional `{kitsu_id?}` form, which Discover+ can't serve. `{id}` is a plain placeholder, present in every build, and always populated, so it can never null the URL.

`anilist_id=` and `kitsu_id=` are still accepted for URLs generated before this, and both bare (`12345`) and prefixed (`kitsu:12345`) forms work.

What changes on this path:

- **Art** is the provider's single cover image. Burned-in-text scanning and backdrop rescue stay off for these covers, but when the request also carries a TMDB id, PostersPlus fetches its language-aware logo list and composites the best match by default. If the anime provider is unavailable or misses a title, a supplied TMDB id temporarily falls back to normal TMDB art without caching the degraded result. Anime cover art is ~0.72 aspect against the 500×750 canvas, so roughly 8% is cropped from the sides. Kitsu's `original` images are ~920×1270 and downscale cleanly; AniList's are ~460×636 and are upscaled slightly, so **prefer `kitsu_id` when your client has both**.
- **Ratings** include the provider score from the same response as the art, at no extra request. When an IMDb id is also supplied, that score joins the normal MDBList provider set instead of replacing it. Give the `anilist` or `kitsu` source a non-zero weight to use it. Note both score high and compressed (anime clusters ~65–80, and a poor show still scores mid-50s), so blend deliberately rather than matching your Letterboxd weight.
- **Quality badges** keep working — Torrentio, Comet, AIOStreams, and compatible QualiCache sources accept anime-native stream ids, so the id passes straight through when no IMDb id exists.
- **Sashes and enrichment** use any accompanying IMDb/TMDB ids for awards, trending, age ratings, logos, and release data. Without those ids, provider-only requests are limited to lifecycle status such as airing, ended, or cancelled.
- **Ids filled in.** A request with only the anime id takes its TMDB and IMDb ids from the community mapping. The mapping reaches new releases weeks late, so for an id it doesn't know yet PostersPlus follows AniList's prequel links (a later season takes its first season's ids, as the mapping itself would give it) and otherwise searches TMDB for a show whose name is exactly the anime's, in Animation, starting within a year of it. Found ids are kept for two weeks, a miss for a day. Without a TMDB id at all, a landscape poster uses the provider's own wide art (AniList's banner, Kitsu's cover image) before the genre canvas.

If you only want MyAnimeList *scores* on anime that already has an IMDb id, you don't need any of this — MDBList already returns a `myanimelist` rating, so just give that source a non-zero weight.

### Operator endpoints

These are gated behind `access_key` when one is configured:

- `GET /stats`: cache row counts / sizes plus live runtime state (in-flight renders, background fetches, MDBList key cooldowns). Handy for spotting issues before they surface.
- `GET /debug/fallback-gallery`: a gallery of every genre's no-art fallback card (mascot + genre font), also reachable via the **Preview fallback art** button in the configurator's Logo section.
- `GET /admin/api/status`, `GET`/`PUT /admin/api/settings`, `POST /admin/api/restart`: the [admin dashboard](README.md#admin-dashboard)'s API, gated by `ADMIN_KEY` (header `X-Admin-Key`), not `access_key`.
- `GET /admin/api/watchlist`: the [watchlist marker](CONFIGURATION.md#watchlist-marker)'s snapshot state and, for SIMKL, whether the account is linked and any link code awaiting approval. `POST /admin/api/watchlist/simkl/link` issues a code now rather than on the loop's hourly re-prompt; `POST /admin/api/watchlist/simkl/unlink` forgets the account (revoking a V2 grant at SIMKL), drops the snapshot and re-renders the posters that carried the sash. All three back the dashboard's SIMKL panel and take the admin key like the rest.

---

## Award Sashes

Sashes display contextual metadata about a title - awards, festival recognition, notable cast or crew, and more. The first matching sash in the priority list is shown.

| Sash | Triggers on |
|---|---|
| Watchlist | The title is in the instance's configured watchlist (`WATCHLIST_SOURCE`, self-hosted only). First in the default order — inert on instances without one |
| Oscar Winner, Emmy Winner | Oscar Best Picture winner, Emmy Outstanding Drama/Comedy/Limited winner |
| Globe Winner | Golden Globe winner (film drama/comedy, TV drama/comedy/limited) |
| Festival Prize | The top prize by name (Palme d'Or, Golden Lion, Golden Bear, Golden Leopard, Sundance GJ), or "Cannes Winner"-style wording for any other prize at those five festivals |
| Oscar Nominee, Emmy Nominee | Oscar Best Picture nominee, Emmy Outstanding nominee |
| Globe Nominee | Golden Globe nominee (same categories as above) |
| Notable Studio | A24, Neon, Pixar, and other curated studios |
| Notable Director | Curated list of notable directors |
| Notable Cast | Curated list of notable cast members |
| Trending | Rank 1–`TRENDING_FETCH_COUNT` (default top 40) in TMDB's list or the configured movie/TV trending source; AniList's list for an AniList id when the [trending catalogs addon](CONFIGURATION.md#trending-catalogs-addon) is on |
| New Season | TV show with a recent or upcoming S2+ season premiere |
| Returning | TV show with a recent or upcoming non-premiere episode |
| Premiere | Show initial release within the last two weeks, dated when Show Date is on: `Premiered Oct 2`. Below Airing in the default order, so a new show that is on air reads `Airing Oct 15` |
| Just Added | Movie with a recent TMDB digital/TV release date |
| Season Finale | Recently completed final TV season |
| Blockbuster | Movie among the `BLOCKBUSTER_TOP_N` (default 10) highest-grossing films of its release year by TMDB worldwide revenue, with at least `BLOCKBUSTER_MIN_REVENUE` (default $100M, in today's dollars, inflation-adjusted to the release year) gross. One cached TMDB lookup per release year |
| Cult Classic | Curated list of cult classics |
| Foreign Language | Non-English language title. On anime (requested by an anime id, or TMDB's Animation on a Japanese original) it ranks last; `anime_foreign_sash=false` leaves it off anime altogether |
| Newly Streaming | Legacy combined recency signal |
| Metacritic Must-See | High Metacritic score |
| True Story | Based on a true story |
| Short / Mini / Binge | Short film, miniseries, or bingeable series |
| Trending (Broad) | Lower-ranked trending titles, rank `TRENDING_FETCH_COUNT`+1–`TRENDING_BROAD_FETCH_COUNT` (default 41–100) |
| Release Status | Title's current release state: Cinema / Streaming / Physical / Production for movies, Airing / Renewed / Ended / Cancelled / Production for TV. Airing means episodes are actually going out (one aired in the last fortnight, or the next is due within one); a show between seasons is Renewed when TMDB lists its next season, and shows no status when nothing is announced. With dates on, a series is dated the same way a movie is: `Premieres Dec 25` for an unaired show, `Season 3 Mar 4` for a dated next season, `Returns Jan 8` after a mid-season break. Lowest default priority; movies require an extra TMDB API call the first time. When TMDB has dated an unreleased movie, the sash shows the date and what it opens instead — `Cinema Oct 16`, `Streams Oct 23`, or `Cinema Dec 2027` a year or more out (in cinemas: the next digital/disc date; in production: the first release anywhere). A show TMDB calls Ended or Cancelled is checked against TVDB (with a TVDB key): when TVDB lists a season past TMDB's last and has a future or recent episode, it reads Renewed (`Season 2 Oct 20`) or Airing instead, as Cyberpunk: Edgerunners did while TMDB still had it as a one-season miniseries. `release_status_dates=false` keeps the bare status. A show that is on air is dated with its next episode, `Airing Oct 15`, when TMDB has one scheduled; `airing_dates=false` keeps it plain `Airing` |

Sash priority order is configurable in the web configurator via drag-and-drop. The Primary Client selector sets the edge insets for everything drawn on the poster's top or bottom edge: Stremio TV, Nuvio, Plex, and Jellyfin use `0` for both; Stremio Desktop/Web use `0.007` at the bottom (the rating bar) and `0.004` at the top (the notch, and the trending ribbon, which grows upwards by that much). The configurator has no sliders for them, but a URL can still override the top with `sash_badge_inset` and the bottom with `bar_bottom_inset`, and the configurator keeps either when it imports a URL carrying one. Individual sashes can be disabled entirely with the ✕ button - disabled sashes are serialised as `-slot_name` in the URL (e.g. `&sash_priority=wins,cast,-trending`).

`sash_priority` also accepts a shorter *diff* form, written against the default order and marked by a leading `default2` token: `-slot` removes a sash and `slot@N` moves one to position N (0-based). `&sash_priority=default2,-cult,festival@0` promotes the festival sash and drops the cult one, in place of naming all thirty slots. A diff that opens with the older `default` counts positions in the order before Premiere moved under Airing, so saved URLs keep their order. The configurator emits whichever form is shorter, and the full list keeps working exactly as before - including an all-exclusions value, which still means every sash off rather than the default order minus those.

In Notch mode, the label is sized from the notch height, so `sash_badge_size_h` (Height) scales the text along with the badge. To tighten the empty space above and below the label *without* resizing it, use `sash_badge_pad` (Padding, default `1.0`, range `0.5`–`1.5`) — it trims only the vertical padding and leaves both the font and the badge width untouched. `sash_badge_inset` is a different control again: it shifts the whole notch up or down rather than reshaping it. Padding stops shrinking once the label's line height is reached, so low values crop the gap, never the glyphs.

The frosted notch can also sit to one side with `sash_badge_pos` (default `center`): `left`/`right` float a rounded chip in from that top corner, sized to the label instead of the notch's minimum width. `sash_chip_y` (Vertical Position, default `0`, range `-0.02`–`0.15`, a share of the poster's height) moves the chip down from the corner, and top badge groups beside it follow; `sash_chip_x` (Horizontal Position, default `0`, range `-0.045`–`0.25`, a share of the poster's width) moves it in from its corner towards the middle, or out to the edge below zero, and badge groups beside it make room. On `auto` both apply only to posters where the chip goes to the side, never to a centred notch. `sash_badge_inset` still adds to it. `auto` (with `badge_display_mode=7`) decides per poster: when a title has graphic badges along the top it moves the chip beside them — to the right of a top-left group, to the left of a top-right or `chip` group, which then takes the right — and when it has none there it stays a centred notch, so a poster without badges doesn't look empty on one side. Beside an auto chip, a `chip` group is spread over the space the chip leaves: equal gaps from the chip to each badge, the last on the margin, so the spacing follows the chip's width; the group's spacing is then the least gap allowed. `auto_hug` places the notch the same way but starts that group right against the chip, at its own spacing, growing outwards — the far corner stays clear for the watched and watchlist marks some clients draw there. With groups in both top corners it stays centred. With the notch on the left, the quality/age badges (every `badge_display_mode` except hidden) move to the same spot on the right. Other notch styles always draw centred. `edge_left` / `edge_right` hang the notch off that side edge of the poster instead, in any style, its label turned to run along the edge (bottom to top on the left, top to bottom on the right); `sash_edge_y` (0.05–0.95, default 0.5) is where its middle sits down the poster. An edge notch leaves both top corners free, so a trending rank on the opposite side doesn't move it, and top badge groups keep the side chip's line.

`sash_badge_opacity=0.0–1.0` sets how solid the black, silver and gold notch bodies are (the label and trim are unchanged). `0.90` is how they have always drawn and is the default; `1.0` is solid. The frosted notch has its own `sash_badge_frost_opacity`.

`quality_after_digital=true` ignores the stream quality a film turns up with before its digital release, in every badge mode and on both shapes: until then a `4K` or `WEB-DL` is a cam or a mislabel. A film counts as out once TMDB's digital or disc date has passed, or an r/movieleaks post confirms it (the release-status sash's own rule, no sash needed); before that it is drawn as if no quality was found, so `greyscale_no_quality` can greyscale it and `cinema_greyscale_skip_if_available` has nothing to go on. A series counts as out once its first episode has aired: before that its quality is ignored the same way, while a show between seasons keeps it, even when TMDB still calls it In Production. Off by default.

`badge_display_mode=7` (**Graphic Badges**) draws Dolby Vision, Dolby Atmos (one combined *Dolby / VISION • ATMOS* mark when both are in the same group), DTS:X (drawn as the "dts" letters alone, so it holds the row's height without outweighing it; plain DTS is never shown), HDR10/HDR10+, resolution (`4K` / `HD`) and the age certificate (`PG-13`, `TV-MA`, ...; another country's with `badge_cert_country`) in up to four groups, `badge_group1` to `badge_group4`. Each is `anchor:max:badges[:size[:spacing]]`. The anchor is `chip` (the top corner the notch or sash leaves free, on the side chip's line), `tl`, `tr`, `bl`, `br`, `above_logo` / `below_logo` (centred on the title logo or fallback title text, just above or below wherever it landed, so it follows each logo's height; moved further off if the rating is in the way, and bottom centre on posters with no logo drawn), or a custom position `x,y,align` in fractions of the poster (e.g. `badge_group2=0.955,0.14,r:2:res,cert`); max is 1–4; badges are any of `video`, `audio`, `res`, `cert`, `network`, `studio`, `cinema` in the order they should appear. `cinema` is a small disc on a film that is still only in cinemas, or not out anywhere yet — the same Cinema / Production status the release-status sash uses, without needing that sash or a slot in `sash_priority` (a leak confirmed by r/movieleaks takes it off, as it does the sash). It shows the day the film reaches home, its first future digital or disc date, as the month over the day (`OCT` / `16`); with no such date, a popcorn bucket for a film in cinemas or a clapperboard for one still in production. A series gets it only while it has yet to air: its premiere date, or the clapperboard when none is set. A renewed or returning series doesn't, as the disc can't say which kind of date it is. `badge_cinema_style` is its look: `auto` (default) takes its tone from the art it sits on, a white-to-silver disc over dark art and black-to-grey over light; `frosted` is the frosted notch's glass, the poster blurred under its tint. The popcorn badge's old colours (`timing`, `red`, `black`, `white`) are read as `auto`. `badge_quality_style` is the quality badges' look (landscape's own is `landscape_badge_quality_style`): `solid` (default) draws the filled `4K` / `HD` / `HDR` boxes and the bare Dolby and DTS:X marks; `frosted` puts each on a chip of the frosted notch's glass, the poster blurred under its tint, with the mark or label in the tint's ink. `badge_cert_style` and `badge_logo_style` make the same choice for the certificate and for the network and studio logos: `solid` (default) is the outlined certificate box and the bare white logo; `frosted` puts each on the same glass chip, the logo sized to sit inside it (a `badge_logo_scale` above 1 grows the chip with it). `network` is a TV show's network logo (Netflix, HBO, Apple TV, BBC One, ...), or for a film made by a streamer's own studio (Netflix, Netflix Animation, Apple, Apple Studios, Amazon Studios, Amazon MGM Studios, HBO, HBO Films, HBO Documentary Films) that streamer's; films a streamer only distributed aren't marked, as TMDB lists only production companies. `studio` is whichever of the title's production companies comes first on a curated list of ones people know (bigger studios first, so Die Hard shows 20th Century Fox rather than Silver Pictures) and whose logos read at badge size (Pixar, A24, NEON, Marvel Studios, Lucasfilm, Blumhouse, Illumination, LAIKA, Searchlight, Focus Features, Universal, Warner Bros., Legendary, MGM, Miramax, Lionsgate, Summit, TriStar, Working Title, Skydance, StudioCanal, Film4, MUBI, Cartoon Saloon, Studio Ponoc, Toei Animation, Kyoto Animation, ufotable, MAPPA, 20th Century, DreamWorks, Paramount, New Line, Castle Rock, Carolco, Lightstorm, CJ Entertainment, Studio Ghibli, Bad Robot, Syncopy, Toho, Silver Pictures, Big Talk and more); other companies are never shown. Both are TMDB's logos drawn as white marks, downloaded once and kept in `/app/cache/company_logos`. They are sized to carry about the same weight whatever their shape: each covers about the area of a box 2.6 row heights wide, so a long wordmark is drawn shorter than the row and a compact emblem taller (up to 1.15 rows, centred on the row) and none runs wider than 3.8 rows, a heavy logo's limits shrinking with its ink, and that area is weighed by the logo's ink, so a solid logo is drawn smaller than a thin outline one. `badge_logo_scale=0.5–2.0` (default `1.0`) multiplies that size (`landscape_badge_logo_scale` on landscape). Where a logo doesn't fit on its group's line beside what is already there (Minimalist's genre and year, say), it is drawn smaller, down to 60%, before the group moves off that line. `docker exec postersplus python3 tools/logo_sheet.py` draws every logo the instance has downloaded on one sheet, at badge size, into `/app/cache/logo_sheet.png`. Size is the group's row height (10–60, default 20, which matches the chip) and spacing the space between its badges as a fraction of the poster's width (0–0.08, default 0.028), e.g. `bl:2:res,cert:28:0.02`; both are left out at their defaults. The default is `badge_group1=chip:4:video,audio,res,cert` and no other groups, and a badge listed in more than one group stays in the first. Groups are placed in order, each seeing the ones before it, so two aimed at the same corner stack rather than overlap. Top groups sit on the chip's line (the notch's own line when it is centred), bottom groups on the bottom margin — level with Minimalist's text. Each group looks at what the logo, rating, sash and the earlier groups actually drew and uses the space that is left: where its corner is taken (the frosted bar, Minimalist's Split layout, a diagonal sash, the chip itself) it slides away from the edge until its first badge fits, and badges that still don't fit beside it drop from the end of its list. `badge_overflow=hide` (default `move`; landscape's own is `landscape_badge_overflow`, never read from the plain name) keeps every group on its own line instead: a group whose line is taken drops the badges that don't fit there from the end of its list, and is left out when none do. A custom position is for dodging something the canvas can't see, such as a badge your client draws over the poster, so it stays exactly where it is put: `y` is the row's centre line, and `align` says which part of the row sits at `x`: `l` its left edge (the row grows rightwards), `c` its centre, `r` its right edge (grows leftwards). That edge stays put however many badges a title has. Without an `align`, the nearer edge of the poster decides. Only badges that would run off the poster are dropped. `badge_min_score` gates the quality marks but not the certificate, network or studio. Only a layout with a quality badge (`video`, `audio` or `res`) in some group asks the quality source for anything: with just the certificate, network and studio there is no quality fetch, `wait_for_quality` doesn't hold the poster back, `greyscale_no_quality` doesn't apply, and no quality source needs to be configured; `badge_height` isn't used in this mode, each group having its own size. The certificate, network and production companies come from one TMDB call per title per month (its details, with the release dates or content ratings appended, which carry every country's certificate at once). `badge_cert_country` (an ISO 3166-1 code, default `US`; one setting for both shapes) picks whose certificate the `cert` badge shows, as that country's board issues it (`GB` 12A, `DE` 16, `AU` MA 15+, `SE` 11). Any country costs no further call. Only the certificates a country's board issues are drawn (TMDB's per-country certification lists, without NR / Unrated / Exempt), so a stray value TMDB holds is skipped; a film takes its theatrical certificate first. The certificate falls back to MDBList's age (`14+`) when the chosen country has none, and never to another country's. The Dolby and DTS:X marks are fetched once from Wikimedia Commons, pinned by SHA-1, and kept in `/app/cache/commons`; until they are there, or if Commons serves a different file, those marks are simply left out.

The `legacy` badge slot draws one of the badges the older display modes drew, picked by `badge_legacy_style` (one setting for both shapes): `notch` (default, the Quality Notch tier pill), `bookmark` (the Quality Bookmark fold), `row` (the Quality Badge Row), `combined` (the Combined Badge; `combined_badge_stacked=true` stacks it), `quality_age` (the age rating in the quality tier's colour) or `age` (the age rating in silver, which asks the quality source for nothing). Each keeps its old mode's minimum-quality rule, and at a group's default size draws at its old default height; the group's size scales it from there. The bookmark isn't laid out in the row: it hangs from its group's corner (`tl`, `tr`, `bl`, `br`, the bottom ones flipped; `chip` and the logo anchors take the top corner the notch or sash leaves free; a custom group the nearest corner), drawn before the groups so the rest of its group, and every other group, lays out around it. The old modes (`badge_display_mode=1`–`6`, with `badge_height`, `badge_anchor_x/y` and `badge_gap`) still render as they did; the configurator now offers Graphic Badges only, and imports an old mode as its legacy style alone in group 1, at a custom position where it was drawn (the bookmark beside the chip).

---

## Ratings

Scores from multiple providers are normalised to a 0–100 scale and combined using configurable weights. Default weights use Letterboxd with Trakt fallback for movies, and Trakt (80%) and Rotten Tomatoes (20%) for TV. Weights are fully adjustable in the web configurator.

Weights renormalise over the sources actually present for a title, so a source with no score contributes nothing rather than dragging the average down. That makes the anime-only sources safe to weight: `myanimelist` (via MDBList, for anything with an IMDb id) and `anilist` / `kitsu` are inert on everything else. All three default to a weight of `0`.

AniList and Kitsu scores come from those sites, not MDBList. A title requested by [anime id](#anime-ids-anilist--kitsu) has its own site's score. Any other anime title, and the other site for an anime-id request, is matched to both sites through the anime id list (`ANIME_ID_MAP_ENABLED`): its TMDB or IMDb id finds each site's entry, and a series with several seasons uses the first. The scores are fetched only when a weight or a [rating badge](#rating-badges) uses them, and cached with the anime metadata.

### Anime Weights

Anime can score with its own weights. `anime_movie_weights` and `anime_tv_weights` take the same `source:weight` list as `movie_weights` / `tv_weights`, and apply to any title that has a `myanimelist`, `anilist` or `kitsu` rating — that is the whole test, no genre guesswork. MDBList returns a MyAnimeList score for the anime it knows, so a title requested by ordinary TMDB/IMDb id qualifies just as an anime-native request does.

Both parameters are opt-in. A URL that names neither scores its anime with the movie and TV weights exactly as before, so existing URLs are unaffected. In the configurator, the Weights tab's **Separate Anime Weights** toggle reveals the two groups.

The source lists are what MDBList actually returns for anime. Anime films carry every movie source. Anime series never carry a Metacritic critic score or a Roger Ebert review, so `anime_tv_weights` does not offer them; Letterboxd, which `tv_weights` omits, does appear for about half of anime series and is offered.

| Parameter | Sources |
|---|---|
| `anime_movie_weights` | `myanimelist`, `anilist`, `kitsu`, `letterboxd`, `trakt`, `tomatoes`, `popcorn`, `imdb`, `metacritic`, `metacriticuser`, `tmdb`, `rogerebert` |
| `anime_tv_weights` | `myanimelist`, `anilist`, `kitsu`, `trakt`, `tomatoes`, `popcorn`, `imdb`, `metacriticuser`, `tmdb`, `letterboxd` |

`debug=1` reports `is_anime` and the `rating_weights` a title was scored with.

### Custom Rating Sources

The operator can add rating sources of their own with `CUSTOM_RATING_SOURCES`, a JSON array of `{"name", "url", "icon"?}`:

```json
[{"name": "Critics", "url": "https://ratings.example/rating/{type}/{imdb_id}"}]
```

- `url` is called for each title with its placeholders filled in, URL-encoded: `{type}` (`movie` or `series`), `{imdb_id}`, `{tmdb_id}`, `{title}` (TMDB's title, in the request's language) and `{year}`. A title missing one of the values it uses is skipped for that source.
- The answer is an HTTP 200 with JSON `{"value": 7.6, "scale": 10}`. `scale` defaults to 10, and `value` must be between 0 and `scale`. Anything else (another status, a redirect, other JSON) is no rating.
- A request uses a source by its name in lowercase letters and digits (`critics`), like a built-in source: in `movie_weights` / `tv_weights` (`movie_weights=critics:0.5,letterboxd:0.5`), the anime weights and `rating_badges`. It is asked only for a title whose weight set counts it or whose badges show it (after `rating_badges` kinds). The score is put out of 100 for the weights. A source the server doesn't have is ignored. The URL itself can't be sent in a request.
- `icon` (optional, a `data:image/png;base64,…`, `data:image/webp;base64,…` or `data:image/svg+xml;base64,…` URI, at most 2048 px a side) is the source's badge mark. Without one, or when it isn't a usable image, the badge prints the source's name before its score. `rating_badge_scale=native` prints the score on the source's own scale (`7.6`).
- Ratings are cached for 6 hours. A source may answer "no rating" for a title it is still looking up, so a poster drawn without a source it uses is kept only briefly (`PROVISIONAL_CACHE_TTL`) and the source is asked again a minute later. A second "no rating" is taken as final for 10 minutes and the poster is kept as usual.
- A source that errors or doesn't answer within 3.5 s is not asked again for a minute, for any title; meanwhile its rating counts as missing and posters that use it stay short-lived.

### Rating Badges

`accent_bar_style=edge` (default `floating`) draws the portrait Rating Bar (`rating_display_mode=1`) as landscape's: a thin strip along the very bottom edge, flush left and as long as the score, in the same palette and glow, instead of the floating bar `accent_bar_bottom_ratio` places. `bar_bottom_inset` raises it by the client's crop.

`score_color_mode` picks the Rating Bar's palette: `2` Prestige (default), `0` Light, `1` Dark/light, `3` Custom (`score_custom_palette`) or `4` Frosted. Frosted fills the bar with the poster's own frost tint rather than a colour for the score, the one the frosted Bar, a frosted notch and a poster-coloured sash take (with `frost_reference` and the frost saturation they share), so the bar matches them; `score_glow_color=match` glows in it too. Landscape's Rating Bar takes it as `landscape_score_color_mode=4`, from its badge's tint. Minimalist's score text reads `4` as Prestige.

`rating_badges` shows individual sites' scores, each behind that site's logo, in place of the ★ and the weighted score: after the genre in Clean (`rating_display_mode=2`), before each score in Minimalist (`3`), and after the year and genre in the Bar (`4`), in place of its "★ score". It takes a comma list in display order, up to 6, from `pplus` (the weighted score itself, under the Posters+ mark), `imdb`, `tomatoes`, `popcorn`, `metacritic`, `metacriticuser`, `letterboxd`, `trakt`, `tmdb`, `rogerebert`, `myanimelist`, `anilist` and `kitsu`: for example `rating_badges=imdb,tomatoes`.

- `rating_badge_max=1–5` draws at most that many: the first ones down the list that the title has a score from, so the sites further down stand in when one is missing (`rating_badges=imdb,letterboxd,tomatoes&rating_badge_max=1` shows IMDb, or Letterboxd where there is no IMDb score). Without it, as many as fit are drawn.
- A site can be limited to some kinds of title by adding `:` and any of `m` (movies), `t` (TV), `f` (anime movies) and `s` (anime series), with `a` short for both anime kinds: `rating_badges=imdb:mt,tomatoes,myanimelist:a` shows IMDb on movies and TV, MyAnimeList on anime only, and Rotten Tomatoes on everything, and `rating_badges=letterboxd:mf,imdb:ts` shows Letterboxd on movies and anime movies, IMDb on TV and anime series. Anime titles count only as `f` or `s`, never as `m` or `t`. A title counts as anime when it was requested by anime id or has a score from an anime site, and as a film or series by its type, the same rule the anime weights use.

- A site the title has no score from is skipped. A title with a score from none of them keeps the weighted score.
- Only as many as fit on the line are drawn, first ones first. The rest of the label keeps its room and the badges get what is left: Clean's large type usually fits one or two beside the genre, and the Bar two or three after the year and genre (more with Hide Year or Hide Genre). With nothing else on the Bar, the badges are spread evenly across it.
- Rotten Tomatoes shows a fresh tomato or a splat, and the Popcornmeter an upright or spilled bucket, split at 60% as on the site. Roger Ebert, which publishes no logo, is a thumbs-up.
- `rating_badge_style=mono` draws every badge in the colour of the text beside it, as a solid shape with the logo cut out (Rotten Tomatoes as a tomato with "RT" cut out of it), so a tinted vignette can't clash with a logo's colours. The default `color` keeps each site's own.
- `rating_badge_scale=native` (default) prints each score the way the site does (`7.8`, `92%`, `3.9`). `normalized` puts them on the weighted score's scale, following the mode's out-of-10 switch.
- `rating_badge_spacing` sets the gap between badge entries as a fraction of the row's font size, from `0` (touching) to `3` (wide), default `0.55`. `rating_badge_spacing=auto` spreads the entries evenly across the row instead: in Clean, Minimalist (when the badges stand alone), the Bar (from padding to padding, with or without its year/genre label), and landscape's Info Line when the badges are the only thing on it. Alone on the Bar the badges already spread evenly. Landscape has its own `landscape_rating_badge_spacing` (`_rbsp`), falling back to the portrait value.
- The Rating Bar (`1`), Minimalist's Year layout and the Bar's year-only or sash labels (`bar_append=year` / `sash`) print no score, so they draw no badges. Neither does landscape, nor a hidden rating.

`meta_order` sets the order genre, year and rating print in, as all three names comma-separated (`year,genre,rating`), in every mode and shape that prints more than one of them; a field a mode doesn't print is skipped, and without it each mode keeps its own order. A score that comes first carries its own ★ where its style uses one. In Minimalist's Split layout the score keeps its own margin: the right one, or the left when it comes first. Rating badges follow the score's place. `landscape_meta_order` sets landscape's own, falling back to `meta_order`.

The logos are downloaded once per instance and none ship with PostersPlus. See the [README](README.md#license) for sources.

---

## Poster Translations

Text rendered onto posters (genre labels and info-sash labels) can be localised. The language follows the request's **poster/logo language** setting.

`original_labels` gives a title's labels in its own language instead: a comma list of original languages (`original_labels=ar` or `ar,he`), and a title first made in one of them has its genre and sash labels translated into that language, and a text title standing in for its logo drawn as its original title (when a label font has its letters). Every other title keeps the request's language. A language with no file here is left as it is. Off (blank) by default.

A language file may give its own digits as `"digits"` (ten characters, zero first; `ar.json` has `"٠١٢٣٤٥٦٧٨٩"`). They are used for the trending rank, release dates, season numbers and the year; scores, ratings and names such as "A24" keep 0-9.

To add a language, copy `languages/en.json` to `languages/<code>.json` (e.g. `fr.json`) and translate the **values** only; the keys are the canonical English strings and must stay unchanged. Translation is display-only with per-key English fallback: any missing key, malformed file, or language with no JSON falls back to English, so partial translations are safe.

Region-qualified files (`pt-br.json`) are supported and take precedence over the bare language (`pt.json`) for a `pt-br` request. Note that this differs from how region-qualified **artwork** is selected: a region file wins per *table*, not per *key*, so a `pt-br.json` that ships a partial `sashLabels` map does **not** borrow the missing entries from `pt.json` — they fall through to English. Region files should be full copies of `en.json`, not diffs.

`label_font` picks the font poster text is drawn in: `inter` (default), `rubik`, `jakarta` (Plus Jakarta Sans), `manrope`, `montserrat`, `robotocondensed`, `barlowcondensed`, `oswald`, `spacegrotesk`, `exo2`, `fira` (Fira Sans), `opensans` or `almarai`. An operator can upload more in the dashboard (Fonts); those take a `custom-…` key, shown there, and a key the instance doesn't have draws in Inter. It covers the genre / year / rating line, the sash and notch, the Bar, the trending ribbon's caption and the landscape labels; quality and age badges and the trending numeral stay in Inter. A language the chosen font has no glyphs for is drawn in the first font that has them, so Hebrew is always drawn in Rubik, Arabic, Persian and Urdu in Almarai (or Rubik for Arabic and Persian when it is chosen), and Greek or Vietnamese always in Inter. A text title standing in for a missing logo does the same when its genre font can't draw it.

> Note: between them the label fonts cover **Latin, Greek, Cyrillic, Hebrew and Arabic script** (Arabic, Persian, Urdu). Right-to-left text is reordered line by line with the Unicode bidi algorithm, which is all Hebrew needs; Arabic-script posters are laid out with Pillow's raqm, which joins their letters as well (the image installs `libfribidi0` for it; without it they draw unjoined). There are no CJK, Indic or Thai glyphs, so those will not render correctly. `tests/test_i18n_sash_vocabulary.py` fails on any character no label font can draw.
