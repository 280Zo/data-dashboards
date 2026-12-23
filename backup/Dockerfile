# The backup service: the same pinned Postgres image (so pg_dump matches the server) plus age,
# from Debian's signed apt repository, to encrypt the optional export to a public key.
FROM postgres:18.7-trixie@sha256:c699303802144847d238196173655dbbecf7a96aeca1565f2b02eb671a1f0b6b
USER root
RUN apt-get update \
    && apt-get install -y --no-install-recommends age=1.2.1-1+b5 \
    && rm -rf /var/lib/apt/lists/*
USER postgres
