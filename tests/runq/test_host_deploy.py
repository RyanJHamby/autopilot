from pathlib import Path



def test_units_and_bootstrap_install_runq_without_enabling_it():

    root = Path(__file__).resolve().parents[2]
    svc = (root / "deploy/linux/systemd/runq.service").read_text()
    assert "User=apx\n" in svc and "Requires=apx-nft.service apx-dns.service" in svc and "host-run" in svc
    assert "NoNewPrivileges=yes" not in svc            # sudo to apx-agent needs setuid
    b = (root / "deploy/linux/bootstrap.sh").read_text()
    assert "runq.service runq.timer; do" in b and "--notify-host" in b
    assert "enable --now runq" not in b and "enable runq" not in b
