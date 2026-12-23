"""The generated condell and Authorize stubs, from proto/ into proto_gen/ (grpc_tools.protoc).

proto_gen/ is vendored output, excluded from coverage (.coveragerc). Importing this
module makes the generated packages importable as ``condell.v1`` and ``pompeii.authorization.v1``.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "proto_gen"))

from condell.v1 import control_pb2, control_pb2_grpc  # noqa: E402
from pompeii.authorization.v1 import authorization_pb2, authorization_pb2_grpc  # noqa: E402

__all__ = ["authorization_pb2", "authorization_pb2_grpc", "control_pb2", "control_pb2_grpc"]
