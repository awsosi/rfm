#!/bin/bash
# Compile the worker, then the test driver, into /out. See README.md.
set -euo pipefail
W=/repo/workers/FileManagerWorker
mkdir -p /out/packages && cd /out/packages
for package in Newtonsoft.Json:13.0.3 NLog:5.2.8 Topshelf:4.3.0 Topshelf.NLog:4.3.0 CredentialManagement:1.0.2; do
    name=${package%:*} version=${package#*:}
    [ -d "$name.$version" ] || nuget install "$name" -Version "$version" -DependencyVersion Ignore -Verbosity quiet
done
cp Newtonsoft.Json.13*/lib/net45/*.dll NLog.5*/lib/net46/*.dll Topshelf.4*/lib/net452/*.dll \
   Topshelf.NLog*/lib/net452/*.dll CredentialManagement*/lib/net35/*.dll /out/
references=()
for dll in /out/*.dll System.Net.Http.dll System.Net.Http.WebRequest.dll System.Configuration.dll \
    System.Configuration.Install.dll System.ServiceProcess.dll System.Security.dll System.Web.Extensions.dll \
    System.Xml.Linq.dll Microsoft.CSharp.dll; do references+=("-r:$dll"); done
mapfile -t sources < <(grep -o 'Compile Include="[^"]*"' "$W/FileManagerWorker.csproj" | cut -d'"' -f2 | tr '\\' '/' | sed "s|^|$W/|")
csc -nologo -langversion:latest -warn:0 -out:/tmp/worker.exe "${references[@]}" "${sources[@]}"
echo "Worker compiles."
csc -nologo -langversion:latest -warn:0 -main:Driver -out:/out/driver.exe "${references[@]}" \
    /repo/workers/TestDriver/Driver.cs "${sources[@]}"
echo "Driver: /out/driver.exe"
