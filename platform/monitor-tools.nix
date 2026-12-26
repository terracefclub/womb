# Only the programs a monitoring cycle needs, so unrelated tool changes do not rebuild hosts.
{
  pkgs,
  source,
}:
pkgs.runCommand "terrace-monitor-tools" {} ''
  mkdir -p "$out"
  cp ${source + "/https_probe.py"} "$out/https_probe.py"
  cp ${source + "/monitor_capacity.py"} "$out/monitor_capacity.py"
  cp ${source + "/monitor_deliver.py"} "$out/monitor_deliver.py"
  cp ${source + "/monitor_incidents.py"} "$out/monitor_incidents.py"
  cp ${source + "/monitor_units.py"} "$out/monitor_units.py"
''
