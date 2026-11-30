#!/bin/bash

write_systemd_limits() {
    local systemd_dir="$1"
    local service_name="$2"
    local target_dir="$systemd_dir/${service_name}.service.d"
    mkdir -p "$target_dir"
    cat > "$target_dir/99-high-concurrency.conf" << 'EOF'
[Service]
LimitNOFILE=65536
LimitNPROC=16384
LimitSTACK=262144
TasksMax=16384
OOMScoreAdjust=-200
ExecStartPre=-/sbin/sysctl -w net.core.somaxconn=65535 net.ipv4.tcp_max_syn_backlog=65535 net.core.netdev_max_backlog=65535
EOF
}

write_sysctl_limits() {
    local sysctl_dir="$1"
    mkdir -p "$sysctl_dir"
    cat > "$sysctl_dir/999-2rtk.conf" << 'EOF'
# 2RTK NTRIP Caster high-concurrency baseline
net.core.somaxconn = 65535
net.ipv4.tcp_max_syn_backlog = 65535
net.core.netdev_max_backlog = 65535
net.ipv4.ip_local_port_range = 10240 65535
net.ipv4.tcp_tw_reuse = 1
net.core.rmem_max = 16777216
net.core.wmem_max = 16777216
fs.file-max = 2097152
EOF
}

write_compose_runtime_override() {
    local output="$1"
    local service_name="$2"
    mkdir -p "$(dirname "$output")"
    cat > "$output" << EOF
services:
  "${service_name}":
    environment:
      NTRIP_IO_MODE: epoll
      NTRIP_LISTEN_BACKLOG: "32768"
      NTRIP_SOCKET_RCVBUF: "16384"
      NTRIP_SOCKET_SNDBUF: "16384"
    ulimits:
      nofile:
        soft: 65536
        hard: 65536
    pids_limit: 16384
    stop_grace_period: 25s
    sysctls:
      net.core.somaxconn: 65535
      net.ipv4.tcp_max_syn_backlog: 65535
      net.core.netdev_max_backlog: 65535
    deploy:
      resources:
        limits:
          pids: 16384
EOF
}

docker_runtime_args_quoted() {
    printf '%s\n' \
        "--ulimit 'nofile=65536:65536'" \
        "--pids-limit '16384'" \
        "--stop-timeout '25'" \
        "--sysctl 'net.core.somaxconn=65535'" \
        "--sysctl 'net.ipv4.tcp_max_syn_backlog=65535'" \
        "--sysctl 'net.core.netdev_max_backlog=65535'"
}
