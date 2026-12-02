FROM docker.io/library/python:3.14-alpine

RUN apk add --no-cache openssh-client-default \
 && adduser -D -H -u 10001 -s /sbin/nologin tvremote

COPY tv_remote /app/tv_remote

WORKDIR /app
USER 10001
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
EXPOSE 8080
ENTRYPOINT ["python3", "-m", "tv_remote"]
CMD ["serve"]
