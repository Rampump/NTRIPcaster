from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def test_docker_defaults_are_12k_ready():
    dockerfile = (ROOT / 'Dockerfile').read_text(encoding='utf-8')
    compose = (ROOT / 'docker-compose.yml').read_text(encoding='utf-8')

    assert 'NTRIP_IO_MODE=epoll' in dockerfile
    assert 'NTRIP_LISTEN_BACKLOG=32768' in dockerfile
    assert 'NTRIP_SOCKET_RCVBUF=16384' in dockerfile
    assert 'NTRIP_SOCKET_SNDBUF=16384' in dockerfile

    for required in (
        'net.core.somaxconn: 65535',
        'net.ipv4.tcp_max_syn_backlog: 65535',
        'net.core.netdev_max_backlog: 65535',
        'pids_limit: 16384',
        'stop_grace_period: 25s',
        'soft: 65536',
        'hard: 65536',
    ):
        assert required in compose


def test_nginx_stream_can_carry_12k():
    for path in (ROOT / 'nginx' / 'nginx.conf', ROOT / 'docker-deploy.sh'):
        text = path.read_text(encoding='utf-8')
        assert 'worker_connections 65535;' in text
        assert 'worker_rlimit_nofile 65536;' in text
        assert 'proxy_timeout 86400;' in text


def test_direct_docker_run_docs_include_runtime_limits():
    for name in ('DOCKER-TUTORIAL.md', 'DOCKER-TUTORIAL-EN.md'):
        text = (ROOT / name).read_text(encoding='utf-8')
        assert '--ulimit nofile=65536:65536' in text
        assert '--sysctl net.core.somaxconn=65535' in text
        assert '--stop-timeout 25' in text
        assert 'NTRIP_IO_MODE=epoll' in text
