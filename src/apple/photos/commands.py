"""`./apple photos`: back up iCloud Photos to disk and organize the backup."""
from typing import Annotated

import typer

from apple.photos import device, library_commands, library_upgrade, recover, redate, stage, trash
from apple.photos.backup import run as backup_run
from apple.photos.organize import run as organize_run

app = typer.Typer(
    help="Back up iCloud Photos to disk and organize the backup; copy between Photos libraries with PowerPhotos (macOS only).",
    no_args_is_help=True,
)

DryRun = Annotated[
    bool,
    typer.Option(
        "--dry-run",
        help="Change nothing; report what would happen. Same as DRY_RUN=true.",
    ),
]


@app.command()
def backup(dry_run: DryRun = False) -> None:
    """Copy every photo and video from each iCloud account into ICLOUD_ROOT/<name>/originals/.

    Configured by the environment: ICLOUD_ROOT and ICLOUD_ACCOUNTS are required;
    ICLOUD_RCLONE_CONF, ICLOUD_RCLONE and ICLOUD_LOCK_FILE are optional.
    """
    raise typer.Exit(backup_run(dry_run))


@app.command()
def organize(dry_run: DryRun = False) -> None:
    """Build the by-date/ and albums/ hardlink trees beside originals/. Never changes originals/."""
    raise typer.Exit(organize_run(dry_run))


libraries_app = typer.Typer(help="List the libraries in PowerPhotos, or upgrade them (macOS only).", invoke_without_command=True)
libraries_app.callback(invoke_without_command=True)(library_commands.libraries_group)
libraries_app.command("upgrade")(library_upgrade.upgrade_command)
app.add_typer(libraries_app, name="libraries")
app.command("diff")(library_commands.diff_command)
app.command("match")(library_commands.match_command)
app.command("missing")(recover.missing_command)
app.command("find")(recover.find_command)
app.command("import")(recover.import_found_command)
app.command("stage")(stage.stage_command)
app.command("redate")(redate.redate_command)
device_app = typer.Typer(help="Copy the photos of an iPhone or iPad, over USB or from a backup, and import them.", no_args_is_help=True)
device_app.command("list")(device.list_command)
device_app.command("pull")(device.pull_command)
device_app.command("import")(device.import_command)
app.add_typer(device_app, name="device")
trash_app = typer.Typer(help="What the libraries hold in Recently Deleted, and a walk through them in Photos to empty it.", no_args_is_help=True)
trash_app.command("list")(trash.list_command)
trash_app.command("open")(trash.open_command)
app.add_typer(trash_app, name="trash")
app.command("copy")(library_commands.copy_command)
app.command("split")(library_commands.split_command)
