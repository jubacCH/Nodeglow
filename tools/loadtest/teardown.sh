#!/bin/sh
# Remove every container, volume and the network of the load test stack.
docker rm -fv s1-be s1-ch s1-db s1-target s1-gen 2>/dev/null
docker network rm s1-lt 2>/dev/null
echo "removed; delete ${LT_DIR:-/tmp/nodeglow-loadtest} as well (data/ belongs to the container user)"
