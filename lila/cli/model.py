import sys
import os
import re
from pathlib import Path
from typing import Optional, List, Tuple
import typer

if os.getcwd() not in sys.path:
    sys.path.insert(0, os.getcwd())

app = typer.Typer(help="Generate SQLAlchemy ActiveRecord models for Lila.")

_TYPE_MAP = {
    "str": ("String", "String(length=160)"),
    "string": ("String", "String(length=160)"),
    "text": ("Text", "Text"),
    "int": ("Integer", "Integer"),
    "integer": ("Integer", "Integer"),
    "float": ("Float", "Float"),
    "bool": ("Boolean", "Boolean"),
    "boolean": ("Boolean", "Boolean"),
    "date": ("Date", "Date"),
    "datetime": ("DateTime", "DateTime"),
    "timestamp": ("TIMESTAMP", "TIMESTAMP"),
    "json": ("JSON", "JSON"),
}


def capitalize_first(text: str) -> str:
    if not text:
        return text
    return text[0].upper() + text[1:]


def to_snake_case(text: str) -> str:
    s1 = re.sub("(.)([A-Z][a-z]+)", r"\1_\2", text)
    return re.sub("([a-z0-9])([A-Z])", r"\1_\2", s1).lower()


def parse_field_spec(raw: str) -> Optional[Tuple[str, str, bool, bool]]:
    """Parse ``name[:type][?][!]`` into ``(col_name, type_key, nullable, unique)``.

    Examples: ``title:str``, ``price:float``, ``bio:text?``, ``sku:str!``.
    """
    spec = (raw or "").strip()
    if not spec:
        return None
    nullable = False
    unique = False
    if spec.endswith("?"):
        nullable = True
        spec = spec[:-1]
    if spec.endswith("!"):
        unique = True
        spec = spec[:-1]
    if spec.endswith("?"):
        nullable = True
        spec = spec[:-1]
    if ":" in spec:
        col_name, type_key = spec.split(":", 1)
    else:
        col_name, type_key = spec, "str"
    col_name = re.sub(r"[^a-zA-Z0-9_]", "", col_name.strip().lower())
    type_key = type_key.strip().lower() or "str"
    if not col_name or col_name in ("id", "active", "created_at", "updated_at"):
        return None
    if type_key not in _TYPE_MAP:
        type_key = "str"
    return col_name, type_key, nullable, unique


def render_model_source(
    model_name: str,
    table_name: str,
    fields: List[Tuple[str, str, bool, bool]],
    *,
    soft_delete: bool = True,
) -> str:
    """Build clean SQLAlchemy 2.0 BaseModel Python source."""
    if not fields:
        fields = [("name", "str", False, False)]
    imports = {"Column", "Integer", "TIMESTAMP", "func"}
    col_lines = ["    id = Column(Integer, primary_key=True, autoincrement=True, index=True)"]
    for col_name, type_key, nullable, unique in fields:
        sa_import, sa_expr = _TYPE_MAP[type_key]
        imports.add(sa_import)
        opts = [f"nullable={nullable}"]
        if unique:
            opts.append("unique=True")
            opts.append("index=True")
        col_lines.append(f"    {col_name} = Column({sa_expr}, {', '.join(opts)})")
    if soft_delete:
        col_lines.append("    active = Column(Integer, nullable=False, default=1)")
    col_lines.append("    created_at = Column(TIMESTAMP, nullable=False, server_default=func.now())")

    ordered_imports = ", ".join(sorted(imports))
    body = "\n".join(col_lines)
    return (
        f"from sqlalchemy import {ordered_imports}\n"
        f"from lila.core.base_model import BaseModel\n\n\n"
        f"class {model_name}(BaseModel):\n"
        f'    """\n'
        f"    {model_name} Model - Inherits standard CRUD methods from BaseModel.\n"
        f'    """\n'
        f'    __tablename__ = "{table_name}"\n\n'
        f"{body}\n"
    )


@app.callback(invoke_without_command=True)
def default_model(
    ctx: typer.Context,
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Name of the model (e.g., Product)"),
    table: Optional[str] = typer.Option(None, "--table", "-t", help="Table name (defaults to pluralized snake_case)"),
    fields: Optional[str] = typer.Option(None, "--fields", "-f", help="Comma-separated fields, e.g. 'title:str,price:float,notes:text?,sku:str!'"),
    soft_delete: bool = typer.Option(True, "--soft-delete/--no-soft-delete", help="Include soft-delete `active` column"),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Force interactive mode"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags"),
):
    """Create a new SQLAlchemy model file in app/models/."""
    if ctx.invoked_subcommand is None:
        create(
            name=name,
            table=table,
            fields=fields,
            soft_delete=soft_delete,
            interactive=interactive,
            yes=yes,
        )


@app.command()
def create(
    name: Optional[str] = typer.Option(None, "--name", "-n", help="Name of the model (e.g., Product)"),
    table: Optional[str] = typer.Option(None, "--table", "-t", help="Table name (defaults to pluralized snake_case)"),
    fields: Optional[str] = typer.Option(None, "--fields", "-f", help="Comma-separated fields, e.g. 'title:str,price:float,notes:text?,sku:str!'"),
    soft_delete: bool = typer.Option(True, "--soft-delete/--no-soft-delete", help="Include soft-delete `active` column"),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Force interactive mode"),
    yes: bool = typer.Option(False, "--yes", "-y", help="Skip interactive prompts and use defaults/flags"),
):
    """
    Create a new SQLAlchemy model file in app/models/.
    """
    from lila.cli._prompts import ask_confirm, ask_text, banner, is_interactive

    prompt_mode = (interactive or name is None) and not yes
    parsed_fields: List[Tuple[str, str, bool, bool]] = []
    if fields:
        for chunk in fields.split(","):
            parsed = parse_field_spec(chunk)
            if parsed:
                parsed_fields.append(parsed)

    if prompt_mode:
        banner(
            "Lila Interactive Model Builder",
            "Define columns interactively (e.g. title:str, price:float, bio:text?, sku:str!).",
        )
        if not name:
            name = ask_text("Model name (e.g. Product, Order)", required=True)
            if not name:
                typer.secho("❌ Model name cannot be empty.", fg=typer.colors.RED)
                raise typer.Exit(code=1)

    if not name:
        typer.secho("❌ Model name is required (use --name Product).", fg=typer.colors.RED)
        raise typer.Exit(code=1)

    model_name = capitalize_first(name)
    default_table = to_snake_case(model_name) + "s"

    if prompt_mode and is_interactive(yes):
        if not table:
            table = ask_text("Database table name", default=default_table)
        if not parsed_fields:
            typer.echo("  Columns (types: str, text, int, float, bool, date, datetime, json; append ? nullable, ! unique)")
            raw_fields = ask_text("Fields (comma-separated, Enter for default 'name:str')", default="name:str")
            for chunk in raw_fields.split(","):
                parsed = parse_field_spec(chunk)
                if parsed:
                    parsed_fields.append(parsed)
        soft_delete = ask_confirm("Include soft-delete `active` column?", default=soft_delete)

    table_name = table or default_table

    models_dir = Path("app/models")
    models_dir.mkdir(parents=True, exist_ok=True)

    filename = to_snake_case(model_name) + ".py"
    file_path = models_dir / filename

    if file_path.exists() and not yes:
        overwrite = typer.confirm(f"File {filename} already exists. Overwrite?", default=False)
        if not overwrite:
            typer.echo("Operation cancelled.")
            raise typer.Exit()

    content = render_model_source(model_name, table_name, parsed_fields, soft_delete=soft_delete)
    file_path.write_text(content, encoding="utf-8")

    typer.secho(f"✅ Model '{model_name}' created at app/models/{filename}", fg=typer.colors.GREEN)
    typer.echo("➡️  Run 'lila migrate' to sync database tables, or 'lila crud' to scaffold its UI/API.")


@app.command()
def list_models():
    """List all models in app/models/"""
    models_dir = Path("app/models")
    if not models_dir.exists():
        typer.echo("Models directory not found.")
        return
    model_files = [f for f in models_dir.glob("*.py") if f.name != "__init__.py"]
    typer.echo(f"📚 Models found ({len(model_files)}):")
    for f in sorted(model_files):
        typer.echo(f"   • {f.name}")


def main():
    app()


if __name__ == "__main__":
    app()
