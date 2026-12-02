"""Ready-made command line for a :class:`~cli_svckit.api.service.Service`.

``make_cli(service)`` returns a ``typer.Typer`` with two groups:

- ``svc``: the contract-1.0 commands (``svc health --json`` ...) plus ``svc mcp`` (serve the service over stdio);
- ``mcp``: ``mcp info [--json]`` prints how to connect (schema ``svckit.mcp-info/1``).

Parts of the library a command needs that are not in this build make that command print a message and exit 2.
"""

from __future__ import annotations

import json
import sys
from typing import TYPE_CHECKING

from cli_svckit.api.service import MissingFeature, Service, load_join
from cli_svckit.contract.envelope import EXIT_USAGE, METHODS

if TYPE_CHECKING:
    import typer


def _missing(exc: MissingFeature) -> int:
    print(f"error: {exc}", file=sys.stderr)
    return EXIT_USAGE


def _svc_app(service: Service) -> typer.Typer:
    import typer

    try:
        contract_provider = load_join("cli_svckit.compat10", "contract_provider")
        make_svc_app = load_join("cli_svckit.contract.typer_cli", "make_svc_app")
    except MissingFeature as exc:
        reason = exc
        app = typer.Typer(help="svckit contract commands", add_completion=False, no_args_is_help=True)

        def unavailable(method: str) -> None:
            def command() -> None:
                raise typer.Exit(_missing(reason))

            app.command(name=method, help=f"svc {method} (not available in this build)")(command)

        for method in METHODS:
            unavailable(method)
        return app
    contract_app: typer.Typer = make_svc_app(contract_provider(service))
    return contract_app


def make_cli(service: Service) -> typer.Typer:
    """Return the ``typer.Typer`` app for ``service`` (groups ``svc`` and ``mcp``)."""
    import typer

    root = typer.Typer(
        help=service.title,
        add_completion=False,
        no_args_is_help=True,
    )

    svc = _svc_app(service)

    @svc.command(name="mcp", help="Serve this service over stdio (proxies to the running service when it is up).")
    def svc_mcp() -> None:
        try:
            run_stdio = load_join("cli_svckit._mcp.server", "run_stdio")
        except MissingFeature as exc:
            raise typer.Exit(_missing(exc)) from None
        raise typer.Exit(int(run_stdio(service)))

    mcp = typer.Typer(help="Connection info for MCP clients.", add_completion=False, no_args_is_help=True)

    @mcp.callback()
    def mcp_group() -> None:
        """Connection info for MCP clients."""

    @mcp.command(name="info", help="Show how to connect to this service (--json: svckit.mcp-info/1).")
    def mcp_info(json_out: bool = typer.Option(False, "--json", help="print the JSON document")) -> None:
        try:
            info_document = load_join("cli_svckit._mcp.info", "info_document")
        except MissingFeature as exc:
            raise typer.Exit(_missing(exc)) from None
        doc = info_document(service).to_json()
        if json_out:
            print(json.dumps(doc, separators=(",", ":")))
            return
        state = doc["service"]
        print(f"protocol: {doc['protocol']}  profile: {doc['profile']}")
        print(f"service:  {'up' if state['up'] else 'down'}" + (f" (pid {state['pid']})" if state["pid"] else ""))
        endpoint = doc["endpoint"]
        if endpoint:
            print(f"endpoint: {endpoint['url'] or endpoint['unixSocket']}")
        print(f"stdio:    {' '.join(doc['stdio'])}")

    root.add_typer(svc, name="svc", help="svckit service commands")
    root.add_typer(mcp, name="mcp", help="Connection info for MCP clients.")
    return root
