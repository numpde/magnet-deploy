# One complete resolved environment is supplied by the shared builder.
FROM environment AS provider
ARG PRODUCT_ID
RUN install -d -o 65532 -g 65532 -m 0700 /run/interpreter
WORKDIR /build
COPY pyproject.toml ./
COPY magnet_provider/ magnet_provider/
COPY models/ models/
COPY products/ products/
RUN --network=none python -m pip install --no-index --no-deps --no-build-isolation \
    . models/* products/${PRODUCT_ID}/provider \
    && python -m pip check && rm -rf /build
ENV HOME=/tmp PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1 PYTHONUNBUFFERED=1
USER 65532:65532
WORKDIR /tmp
ENTRYPOINT ["magnet-provider-product"]
