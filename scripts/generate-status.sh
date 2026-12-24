#!/bin/sh
# Generate the pinned read-only bindings outside the FastAPI image.
set -eu
cd "$(dirname "$0")/../api"
base=app/native/started_service
uv run --with grpcio-tools==1.78.0 python -m grpc_tools.protoc \
    -I. --python_out=. --pyi_out=. --grpc_python_out=. "$base.proto"
# Keep the channel stub and test servicer. Drop the experimental direct-call API.
sed -i '/^    server.add_registered_method_handlers/q' "${base}_pb2_grpc.py"
