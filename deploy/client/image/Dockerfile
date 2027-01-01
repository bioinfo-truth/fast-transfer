FROM python:3.13-slim
WORKDIR /jobs
COPY --chmod=0444 fast-transfer entrypoint.py /opt/ft/
ENV HOME=/state XDG_STATE_HOME=/state
USER 65532:65532
ENTRYPOINT ["/usr/local/bin/python3", "-ISB", "/opt/ft/entrypoint.py"]
CMD ["local", "list", "--json"]
