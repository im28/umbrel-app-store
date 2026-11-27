# Secrets for im28-bookorbit, derived by umbreld from the device seed. Stable across restarts and
# updates, different per device, and never stored in this repo.
export APP_BOOKORBIT_DB_PASSWORD="$(derive_entropy "${app_entropy_identifier}-db-password" | head -c48)"
export APP_BOOKORBIT_JWT_SECRET="$(derive_entropy "${app_entropy_identifier}-jwt-secret")"
# Encrypts the saved request-source and download-client credentials. If it ever changed, they would
# have to be entered again, so it is derived on its own and never rotated.
export APP_BOOKORBIT_REQUEST_KEY="$(derive_entropy "${app_entropy_identifier}-book-request-key")"
export APP_BOOKORBIT_SHELFMARK_API_KEY="$(derive_entropy "${app_entropy_identifier}-shelfmark-api-key")"
export APP_BOOKORBIT_SHIM_API_KEY="$(derive_entropy "${app_entropy_identifier}-shim-api-key" | head -c48)"
# Shelfmark's login to its Transmission. Both containers get it from here, so it never has to be typed in.
export APP_BOOKORBIT_TRANSMISSION_PASSWORD="$(derive_entropy "${app_entropy_identifier}-transmission-password" | head -c48)"
