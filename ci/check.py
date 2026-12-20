"""Build and verify the same API image that the release job will publish."""
import os
from pathlib import Path
import re
import subprocess
import tempfile


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def main():
    os.chdir(Path(__file__).resolve().parents[1])
    image = "cadence-ci-api:local"
    tests = "cadence-ci-api:test"
    # Resolve Compose placeholders without opening a developer's credentials.
    with tempfile.TemporaryDirectory() as tmp:
        cfg = Path("compose.yaml").read_text(encoding="utf8")
        names = re.findall(r"\$\{([A-Z0-9_]+):\?", cfg)
        env = Path(tmp) / "ci.env"
        env.write_text("".join(f"{name}=ci-only-placeholder\n" for name in sorted(set(names))))
        for file in ("compose.yaml", "compose.monitor.yaml"):
            run("docker", "compose", "--env-file", str(env), "-f", file, "config", "--quiet")
        monitor = Path("monitoring").resolve()
        prom = re.search(r"image: (prom/prometheus:\S+)", Path("compose.monitor.yaml").read_text()).group(1)
        run("docker", "run", "--rm", "--network", "none", "--entrypoint", "promtool",
            "-v", f"{monitor}:/etc/prometheus:ro", prom,
            "check", "config", "/etc/prometheus/prometheus.yml")
    run("docker", "build", "-t", image, ".")
    run("docker", "run", "--rm", "--network", "none", image, "python", "-m", "pip", "check")
    run("docker", "build", "-t", tests, "-", text=True, input=f"""FROM {image}
USER root
RUN pip install --no-cache-dir --disable-pip-version-check reportlab==4.4.3
USER 10001:10001
""")
    suites = sorted(Path("tests").glob("test_*.py"))
    if not suites:
        raise SystemExit("No test suites found")
    for suite in suites:
        print("Testing", suite.name, flush=True)
        run("docker", "run", "--rm", "--network", "none",
            "-v", f"{Path('tests').resolve()}:/app/tests:ro", tests,
            "python", "-B", suite.as_posix())


if __name__ == "__main__":
    main()
