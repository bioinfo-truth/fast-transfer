FROM python:3.13-slim
# Create searchable parents before applying read-only file permissions.
WORKDIR /opt/ft
COPY --chmod=0444 fast-transfer entrypoint.py ./
WORKDIR /jobs
ENV HOME=/state XDG_STATE_HOME=/state
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/python3", "-ISB", "/opt/ft/entrypoint.py"]
CMD ["local", "list", "--json"]
