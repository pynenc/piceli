from typing import Annotated, Any

import typer
from typer.core import TyperGroup

from piceli.cli_contract import core_groups
from piceli.k8s.cli.access import register as register_access_commands
from piceli.k8s.cli.apply import register as register_apply_command
from piceli.k8s.cli.approve import register as register_approve_command
from piceli.k8s.cli.build import app as build_app
from piceli.k8s.cli.builder import register as register_builder_commands
from piceli.k8s.cli.bundle import register as register_bundle_commands
from piceli.k8s.cli.chart import app as chart_app
from piceli.k8s.cli.cluster import register as register_cluster_commands
from piceli.k8s.cli.codegen import app as codegen_app
from piceli.k8s.cli.contract import register as register_contract_commands
from piceli.k8s.cli.cycle import register as register_cycle_commands
from piceli.k8s.cli.deploy_pipeline import deploy
from piceli.k8s.cli.dev import register as register_dev_commands
from piceli.k8s.cli.env import register as register_env_commands
from piceli.k8s.cli.gitops import register as register_gitops_commands
from piceli.k8s.cli.heavy import register as register_heavy_commands
from piceli.k8s.cli.host import register as register_host_commands
from piceli.k8s.cli.importing import app as import_app
from piceli.k8s.cli.infra import register as register_infra_commands
from piceli.k8s.cli.inputs import app as inputs_app
from piceli.k8s.cli.maintenance import register as register_maintenance_commands
from piceli.k8s.cli.mcp import register as register_mcp_command
from piceli.k8s.cli.observe import app as observe_app
from piceli.k8s.cli.operator import app as operator_app
from piceli.k8s.cli.profiles import register as register_profile_commands
from piceli.k8s.cli.publish import publish
from piceli.k8s.cli.registry import register as register_registry_commands
from piceli.k8s.cli.release import app as release_app
from piceli.k8s.cli.render import render
from piceli.k8s.cli.restore import register as register_restore_commands
from piceli.k8s.cli.signing import register as register_signing_commands
from piceli.k8s.cli.state import app as state_app
from piceli.k8s.cli.targets import register as register_targets_command
from piceli.k8s.cli.train import register as register_train_command
from piceli.k8s.cli.trains import register as register_trains_commands
from piceli.k8s.cli.ui import app as ui_app
from piceli.k8s.cli.watch import register as register_watch_command


class CoreFirst(TyperGroup):
    """``piceli --help``: the core commands first, then the extras."""

    def format_commands(self, ctx: Any, formatter: Any) -> None:
        core = [name for name in core_groups() if name in self.commands]
        rows = {
            name: command.get_short_help_str(formatter.width - 22)
            for name, command in self.commands.items()
            if not command.hidden
        }
        # Dispatched before this application is built (``piceli/__main__.py``).
        rows["artifacts"] = "Image builds, delivery and copies, release files."
        with formatter.section("Commands"):
            formatter.write_dl([(name, rows[name]) for name in core])
        with formatter.section("Extras (each has its own docs page)"):
            formatter.write_dl(
                [(name, rows[name]) for name in sorted(rows) if name not in core]
            )


app = typer.Typer(rich_markup_mode=None, cls=CoreFirst)
app.add_typer(build_app, name="build")
app.add_typer(chart_app, name="chart")
app.add_typer(codegen_app, name="codegen")
app.add_typer(import_app, name="import")
app.command("deploy")(deploy)
app.add_typer(inputs_app, name="inputs")
app.add_typer(observe_app, name="observe")
app.add_typer(operator_app, name="operator")
app.command("publish")(publish)
app.add_typer(release_app, name="release")
app.command("render")(render)
app.add_typer(state_app, name="state")
app.add_typer(ui_app, name="ui")
register_contract_commands(app)
register_apply_command(app)
register_approve_command(app)
register_mcp_command(app)
register_access_commands(app)
register_maintenance_commands(app)
register_heavy_commands(app)
register_watch_command(app)
register_restore_commands(app)
register_env_commands(app)
register_gitops_commands(app)
register_registry_commands(app)
register_cluster_commands(app)
register_infra_commands(app)
register_profile_commands(app)
register_bundle_commands(app)
register_dev_commands(app)
register_builder_commands(app)
register_host_commands(app)
register_targets_command(app)
register_train_command(app)
register_trains_commands(app)
register_cycle_commands(app)
register_signing_commands(app)


def _version(value: bool) -> None:
    if value:
        import importlib.metadata

        try:
            version = importlib.metadata.version("piceli")
        except importlib.metadata.PackageNotFoundError:  # pragma: no cover
            version = "unknown"
        typer.echo(f"piceli {version}")
        raise typer.Exit()


@app.callback()
def common_options(
    version: Annotated[
        bool,
        typer.Option(
            "--version",
            help="Print `piceli <version>` and exit",
            callback=_version,
            is_eager=True,
        ),
    ] = False,
) -> None:
    """Kubernetes infrastructure as typed Python: model, plan, apply and observe."""
