# bgutil PO token provider with token values removed from its logs.
# The upstream image logs every minted poToken and the integrity token in
# plain text; this patches those two log calls at build time and fails the
# build if upstream changes and a pattern no longer matches.
FROM brainicism/bgutil-ytdlp-pot-provider:2.0.2

USER root
RUN set -eu; f=build/session_manager.js; \
    grep -q 'this.logger.log(`poToken: ${poToken}`);' $f; \
    grep -q 'this.logger.debug(`Generated IntegrityToken: ${JSON.stringify(integrityTokenData)}`);' $f; \
    sed -i 's|this.logger.log(`poToken: ${poToken}`);|this.logger.log("poToken minted [REDACTED]");|' $f; \
    sed -i 's|this.logger.debug(`Generated IntegrityToken: ${JSON.stringify(integrityTokenData)}`);|this.logger.debug("Generated IntegrityToken [REDACTED]");|' $f; \
    ! grep -q 'poToken: ${poToken}' $f; \
    node --check $f
USER node
