FROM ubuntu:24.04

ARG INSTALLER_FILE
COPY ${INSTALLER_FILE} /opt/inferbench-installer.run
RUN chmod 755 /opt/inferbench-installer.run

CMD ["/bin/bash"]
