FROM ubuntu:24.04

ARG INSTALLER_FILE
ARG INSTALLER_SHA256
COPY ${INSTALLER_FILE} /opt/${INSTALLER_FILE}
RUN set -eu; \
    printf '%s  /opt/%s\n' "${INSTALLER_SHA256}" "${INSTALLER_FILE}" | sha256sum -c -; \
    case "${INSTALLER_FILE}" in \
      *.run) chmod 755 "/opt/${INSTALLER_FILE}" ;; \
      *.tar.gz) mkdir -p /opt/inferbench-installer; tar -xzf "/opt/${INSTALLER_FILE}" -C /opt/inferbench-installer ;; \
      *) echo "unsupported installer archive: ${INSTALLER_FILE}" >&2; exit 1 ;; \
    esac

CMD ["/bin/bash"]
