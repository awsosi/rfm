using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Runtime.Serialization;
using System.Text;
using FileManagerWorker;
using FileManagerWorker.Models;
using Newtonsoft.Json;

/// <summary>
/// Runs the worker's real command handler without Windows, the service or the API:
/// one JSON CommandRequest per line on a TCP port, one JSON CommandResponse per line back.
/// Test only. Arguments: prefixA prefixB prefixC port
/// </summary>
static class Driver
{
    static void Main(string[] args)
    {
        var handler = new CommandHandler(new FileOperations(args[0], args[1], args[2]),
            // Only its progress log is used; the constructor wants certificates and an API
            (ApiClient)FormatterServices.GetUninitializedObject(typeof(ApiClient)));
        var listener = new TcpListener(IPAddress.Any, int.Parse(args[3]));
        listener.Start();
        while (true)
        {
            using (var client = listener.AcceptTcpClient())
            using (var reader = new StreamReader(client.GetStream(), new UTF8Encoding(false)))
            using (var writer = new StreamWriter(client.GetStream(), new UTF8Encoding(false)) { AutoFlush = true })
            {
                string line;
                while ((line = reader.ReadLine()) != null)
                {
                    var response = handler.ExecuteAsync(JsonConvert.DeserializeObject<CommandRequest>(line)).Result;
                    writer.WriteLine(JsonConvert.SerializeObject(response));
                }
            }
        }
    }
}
