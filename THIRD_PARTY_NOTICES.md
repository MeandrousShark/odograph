# Third-Party Notices

This project is licensed under AGPL-3.0 (see [LICENSE](LICENSE)). It also
uses the third-party software, map data, and services listed below. The
license for each dependency is included here so operators and contributors
can find the relevant terms in one place.

## Python dependencies (direct)

These are the direct runtime dependencies listed in `requirements.txt`.
Transitive dependencies (pulled in by these) are not separately listed
here; see `requirements.lock` for the full resolved set.

| Package | License | Notes |
| --- | --- | --- |
| FastAPI | MIT | Verified via package metadata (`License-Expression: MIT`). |
| Starlette | BSD-3-Clause | Verified via package metadata (`License-Expression: BSD-3-Clause`). FastAPI's underlying ASGI toolkit. |
| Uvicorn | BSD-3-Clause | Verified via package metadata (`License-Expression: BSD-3-Clause`). Installed with the `[standard]` extras. |
| Jinja2 | BSD-3-Clause | Package metadata only carries a generic "BSD License" classifier; confirmed the specific variant (3-clause, copyright Pallets) against the license text bundled in the installed package's dist-info. |
| psycopg | LGPL-3.0-only | Verified via package metadata (`License-Expression: LGPL-3.0-only`). |
| psycopg-pool | LGPL-3.0-only | Verified via package metadata (`License-Expression: LGPL-3.0-only`). The Python import name is `psycopg_pool`. |
| Authlib | BSD-3-Clause | Verified via package metadata (`License: BSD-3-Clause`). |
| httpx | BSD-3-Clause | Verified via package metadata (`License: BSD-3-Clause`). |
| itsdangerous | BSD-3-Clause | Package metadata only carries a generic "BSD License" classifier; confirmed the specific variant (3-clause, copyright Pallets) against the license text bundled in the installed package's dist-info. |
| python-multipart | Apache-2.0 | Verified via package metadata (`License-Expression: Apache-2.0`). |
| openpyxl | MIT | Verified via package metadata (`License: MIT`). |
| lxml | BSD-3-Clause | Upstream project license; not re-verified against installed package metadata in this checkout. |

## Native libraries bundled in Python wheels

The app image installs the binary wheels pinned in `requirements.lock`. These
wheels carry third-party C libraries inside them, linked statically or
shipped as shared libraries beside the extension. Wheels that compile only
their own code, or Rust crates that a wheel lists in its own `sboms/`
metadata, are not repeated here.

| Wheel | Bundled libraries (license) |
| --- | --- |
| psycopg-binary | libpq (PostgreSQL License); OpenSSL libssl and libcrypto (Apache-2.0); MIT Kerberos libgssapi_krb5, libkrb5, libk5crypto and libkrb5support (MIT-style); libcom_err (MIT-style); OpenLDAP libldap and liblber (OpenLDAP Public License); Cyrus SASL libsasl2 (BSD-style CMU license); libselinux (public domain); PCRE (BSD-3-Clause); keyutils (LGPL-2.1-or-later); libcrypt (LGPL-2.1-or-later). Shipped as shared libraries in `psycopg_binary.libs/`. |
| cryptography | OpenSSL (Apache-2.0), linked statically. |
| lxml | libxml2 (MIT), libxslt and libexslt (MIT), zlib (zlib License), libiconv (LGPL-2.1), as the wheel's `LICENSES.txt` lists. |
| cffi | libffi (MIT), linked statically. |
| PyYAML | LibYAML (MIT), linked statically. |
| uvloop | libuv (MIT), linked statically. |
| httptools | llhttp and http-parser (MIT), with their texts in the wheel's `licenses/vendor/`. |

## Published database image

The `db` service runs `ghcr.io/meandrousshark/odograph-postgis`, which this
project builds from `docker/postgis/Dockerfile` and publishes. It is the
upstream `nickblah/postgis` image (PostgreSQL 16 and PostGIS 3.6.4 on Debian
bookworm) with Debian's security updates applied and `gosu` rebuilt from
source.

| Component | License |
| --- | --- |
| PostgreSQL | PostgreSQL License |
| PostGIS | GPL-2.0-or-later |
| GEOS | LGPL-2.1-or-later |
| PROJ | MIT |
| GDAL | MIT |
| SFCGAL | LGPL-2.0-or-later |
| gosu | Apache-2.0 |
| Debian packages | Each package's own license, in `/usr/share/doc/<package>/copyright` inside the image |

## Vendored frontend assets (`static/vendor/`)

| Asset | Version | License | In-tree license text |
| --- | --- | --- | --- |
| Leaflet | 1.9.4 (from the file's own `@preserve` header comment) | BSD-2-Clause | `static/vendor/leaflet/LICENSE` (added; the vendored build did not ship its own license file, so the upstream text was copied in alongside it) |
| htmx | 1.9.12 (from the file's embedded `version` string) | BSD-2-Clause | `static/vendor/htmx/LICENSE` (added; the vendored build did not ship its own license file, so the upstream text was copied in alongside it) |
| Leaflet.heat | 1.0.0 (from the file's own `@preserve` header comment; tag `v1.0.0`). `leaflet-heat-global.js` is the package's plain script build, bundling simpleheat 1.0.0 (BSD-2-Clause, same author); sha256 `zQ/yMz3a0jorgZLgeRss+A/udZyzNBISK95et7v9bEo=` (base64) | BSD-2-Clause | `static/vendor/leaflet-heat/LICENSE` (the package's own license file) |

## External software, data, and services

- **OpenStreetMap**: trip and route maps render OpenStreetMap tiles and
  data, which are © OpenStreetMap contributors and licensed under the Open
  Database License (ODbL). This carries an attribution requirement, which
  the app already satisfies: pages that load OSM tiles render an "©
  OpenStreetMap" attribution link on the map. See
  [openstreetmap.org/copyright](https://www.openstreetmap.org/copyright).
- **OSRM**: optional, self-hosted road-snapping and routing. OSRM
  (Open Source Routing Machine) is BSD-2-Clause licensed. This project
  does not vendor or redistribute OSRM; it talks to an instance the
  operator runs themselves.
- **Geoapify**: one of two optional reverse-geocoding/address-autocomplete
  providers, used when `GEOCODE_PROVIDER=geoapify`. This is a third-party
  paid API service, not bundled software. Operators who enable it bring
  their own API key and are responsible for accepting Geoapify's own terms
  of service.
- **Nominatim**: the other optional geocoding provider, used when
  `GEOCODE_PROVIDER=nominatim`. Unlike Geoapify, this isn't a third-party
  runtime dependency: it's self-hosted only, so it's infrastructure the
  operator runs themselves, not a service or terms of use anyone else
  controls. It still queries OSM-derived data, which carries the same ODbL
  attribution requirement as the map tiles above regardless of who's
  hosting the Nominatim instance. An operator running their own is
  responsible for that attribution the same way this project already is
  for its own use of OSM data.
