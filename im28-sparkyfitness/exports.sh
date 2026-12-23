# Secrets for im28-sparkyfitness, derived by umbreld from the device seed. Stable across restarts and
# updates, different per device, and never stored in this repo. Do not rename the identifiers: the
# encryption key decrypts saved provider credentials, and the auth secret decrypts everyone's 2FA.
export APP_IM28_SPARKYFITNESS_DB_PASSWORD="$(derive_entropy "${app_entropy_identifier}-postgres-password")"
export APP_IM28_SPARKYFITNESS_APP_DB_PASSWORD="$(derive_entropy "${app_entropy_identifier}-app-db-password")"
# Must be exactly 64 hex characters, which is what derive_entropy returns.
export APP_IM28_SPARKYFITNESS_API_ENCRYPTION_KEY="$(derive_entropy "${app_entropy_identifier}-api-encryption-key")"
export APP_IM28_SPARKYFITNESS_BETTER_AUTH_SECRET="$(derive_entropy "${app_entropy_identifier}-better-auth-secret")"

# Sign-ups are open only while the folder data/open-signups exists (Files -> Apps -> im28-sparkyfitness
# -> data). A new install has it, so the first account can be made. Delete the folder and restart the
# app to close sign-ups; create it again and restart to let someone in. Updates never bring it back.
if [ -d "${EXPORTS_APP_DATA_DIR:-${EXPORTS_APP_DIR}/data}/open-signups" ]; then
  export APP_IM28_SPARKYFITNESS_DISABLE_SIGNUP="false"
else
  export APP_IM28_SPARKYFITNESS_DISABLE_SIGNUP="true"
fi
