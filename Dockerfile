# webrtcvad has no wheel for the newest Python yet, so it is compiled here
FROM python:3.15-slim AS build
RUN apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt

FROM python:3.15-slim
WORKDIR /app
COPY --from=build /install /usr/local
COPY main.py ./
COPY esphome_gateway ./esphome_gateway
ARG VERSION=dev
RUN echo "$VERSION" > esphome_gateway/VERSION
EXPOSE 8098 8099
CMD ["python", "main.py", "--config", "/config/config.yaml"]
