# Nearly full agent disks show up on the overview

Until now the only disk signal for agents was the trend forecast ("full within 30 days"). It needs two
weeks of history and a growing volume, so a disk that was already at 95 % and stayed there showed up
nowhere.

In the next release every volume an agent reports is checked against two limits under Settings →
Monitoring → Agent disks. Above the warning limit (85 % by default) for three reports in a row, the
volume is listed under "Needs a look" on the overview. Above the critical limit (95 % by default), a
critical incident opens and is sent to your notification channels; it resolves once the volume stays
below the limit again. CD/DVD drives, disk images and snap packages are always full and are left out.
Details are in the operations guide, under "Agent disks".
