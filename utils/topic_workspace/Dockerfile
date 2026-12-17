FROM python:3.11-slim-bookworm
RUN mkdir -p /opt/topic_workspace /work && ln -s /opt/topic_workspace/relay /usr/local/bin/workspace-relay
COPY protocol.py worker.py relay /opt/topic_workspace/
RUN chmod 0555 /opt/topic_workspace/relay
WORKDIR /work
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/python", "-I", "/opt/topic_workspace/worker.py"]
