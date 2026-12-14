using System;
using System.Collections.Generic;
using System.IO;

namespace FileManagerWorker
{
    /// <summary>
    /// Reads the parts of a photo that are not pixel data, so the Central API can run
    /// ExifTool on them without the photo being sent or decoded. Works on the container
    /// structure only (PNG chunks, JPEG segments, TIFF directories, RIFF chunks): pixel
    /// data is skipped by seeking over it.
    /// </summary>
    internal static class ImageHeaderReader
    {
        internal class Range
        {
            public long Offset;
            public byte[] Data;
        }

        /// <summary>Byte ranges of one photo, read within a size limit.</summary>
        private class Collector
        {
            private readonly Stream _stream;
            private readonly long _maxBytes;
            public readonly List<Range> Ranges = new List<Range>();
            public readonly long Length;
            private long _total;

            public Collector(Stream stream, long maxBytes)
            {
                _stream = stream;
                _maxBytes = maxBytes;
                Length = stream.Length;
            }

            /// <summary>Bytes at offset; shorter at the end of the file.</summary>
            public byte[] Peek(long offset, int count)
            {
                if (offset < 0 || offset >= Length || count <= 0)
                    return new byte[0];
                var buffer = new byte[(int)Math.Min(count, Length - offset)];
                _stream.Position = offset;
                int read = 0;
                while (read < buffer.Length)
                {
                    int n = _stream.Read(buffer, read, buffer.Length - read);
                    if (n == 0)
                        throw new EndOfStreamException("file changed while it was read");
                    read += n;
                }
                return buffer;
            }

            public byte[] Add(long offset, long count)
            {
                if (offset < 0 || offset >= Length || count <= 0)
                    return new byte[0];
                count = Math.Min(count, Length - offset);
                _total += count;
                if (_total > _maxBytes)
                    throw new InvalidDataException($"metadata is larger than {_maxBytes} bytes");
                var data = Peek(offset, (int)count);
                Ranges.Add(new Range { Offset = offset, Data = data });
                return data;
            }
        }

        public static List<Range> Read(Stream stream, long maxBytes)
        {
            var file = new Collector(stream, maxBytes);
            var head = file.Peek(0, 12);

            if (StartsWith(head, 0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A))
                ReadPng(file);
            else if (StartsWith(head, 0xFF, 0xD8, 0xFF))
                ReadJpeg(file);
            else if (StartsWith(head, 0x49, 0x49, 0x2A, 0x00) || StartsWith(head, 0x4D, 0x4D, 0x00, 0x2A))
                ReadTiff(file, head[0] == 0x49);
            else if (StartsWith(head, 0x52, 0x49, 0x46, 0x46) && head.Length == 12
                     && head[8] == 'W' && head[9] == 'E' && head[10] == 'B' && head[11] == 'P')
                ReadWebp(file);
            else if (StartsWith(head, 0x47, 0x49, 0x46, 0x38))
                ReadGif(file);
            else if (StartsWith(head, 0x42, 0x4D))
                ReadBmp(file);
            else
                file.Add(0, 64); // Not a known photo: enough for ExifTool to name the type
            return file.Ranges;
        }

        private static bool StartsWith(byte[] data, params byte[] signature)
        {
            if (data.Length < signature.Length)
                return false;
            for (int i = 0; i < signature.Length; i++)
                if (data[i] != signature[i])
                    return false;
            return true;
        }

        private static uint BigEndian32(byte[] b, int i)
        {
            return ((uint)b[i] << 24) | ((uint)b[i + 1] << 16) | ((uint)b[i + 2] << 8) | b[i + 3];
        }

        private static void ReadPng(Collector file)
        {
            file.Add(0, 8);
            long position = 8;
            while (position + 8 <= file.Length)
            {
                var header = file.Peek(position, 8);
                long length = BigEndian32(header, 0);
                var type = System.Text.Encoding.ASCII.GetString(header, 4, 4);
                // Pixel chunks keep only their length and type, so ExifTool can step over them
                file.Add(position, type == "IDAT" || type == "fdAT" ? 8 : length + 12);
                position += length + 12;
                if (type == "IEND")
                    break;
            }
        }

        private static void ReadJpeg(Collector file)
        {
            // Everything up to and including the first scan header; the scan is pixel data
            long position = 2;
            while (position + 4 <= file.Length)
            {
                var marker = file.Peek(position, 4);
                if (marker[0] != 0xFF)
                    throw new InvalidDataException("broken JPEG structure");
                if (marker[1] == 0xFF)
                {
                    position++; // fill byte
                    continue;
                }
                if (marker[1] == 0x01 || (marker[1] >= 0xD0 && marker[1] <= 0xD9))
                {
                    position += 2; // marker without data
                    if (marker[1] == 0xD9)
                        break;
                    continue;
                }
                position += 2 + ((marker[2] << 8) | marker[3]);
                if (marker[1] == 0xDA)
                    break;
            }
            position = Math.Min(position, file.Length);
            file.Add(0, position);
            file.Add(Math.Max(position, file.Length - 2), 2); // end of image marker
        }

        // TIFF tags whose values are positions of further directories
        private static readonly HashSet<int> DirectoryTags = new HashSet<int> { 330, 34665, 34853, 40965 };

        // Photoshop layer pixels: can be hundreds of MB, and is image data
        private const int PhotoshopLayersTag = 37724;

        private static void ReadTiff(Collector file, bool littleEndian)
        {
            Func<byte[], int, int> u16 = (b, i) => littleEndian ? b[i] | (b[i + 1] << 8) : (b[i] << 8) | b[i + 1];
            Func<byte[], int, uint> u32 = (b, i) => littleEndian
                ? b[i] | ((uint)b[i + 1] << 8) | ((uint)b[i + 2] << 16) | ((uint)b[i + 3] << 24)
                : BigEndian32(b, i);
            int[] sizes = { 0, 1, 1, 2, 4, 8, 1, 1, 2, 4, 8, 4, 8, 4 };

            var header = file.Add(0, 8);
            var pending = new Queue<long>();
            var seen = new HashSet<long>();
            if (header.Length == 8)
                pending.Enqueue(u32(header, 4));

            while (pending.Count > 0)
            {
                long directory = pending.Dequeue();
                if (directory < 8 || directory + 2 > file.Length || !seen.Add(directory))
                    continue;
                if (seen.Count > 200)
                    throw new InvalidDataException("too many TIFF directories");

                int count = u16(file.Peek(directory, 2), 0);
                var data = file.Add(directory, 2 + 12L * count + 4);
                for (int i = 0; i < count && 2 + 12 * (i + 1) <= data.Length; i++)
                {
                    int entry = 2 + 12 * i;
                    int tag = u16(data, entry), type = u16(data, entry + 2);
                    long length = (type < sizes.Length ? sizes[type] : 0) * (long)u32(data, entry + 4);
                    bool inline = length <= 4;
                    // Strip and tile positions are small lists; the strips themselves are never read
                    var value = inline || tag == PhotoshopLayersTag
                        ? null : file.Add(u32(data, entry + 8), length);

                    if (!DirectoryTags.Contains(tag))
                        continue;
                    if (value == null)
                        pending.Enqueue(u32(data, entry + 8));
                    else
                        for (int k = 0; k + 4 <= value.Length; k += 4)
                            pending.Enqueue(u32(value, k));
                }
                int next = 2 + 12 * count;
                if (next + 4 <= data.Length)
                    pending.Enqueue(u32(data, next));
            }
        }

        private static void ReadWebp(Collector file)
        {
            file.Add(0, 12);
            long position = 12;
            while (position + 8 <= file.Length)
            {
                var header = file.Peek(position, 8);
                var type = System.Text.Encoding.ASCII.GetString(header, 0, 4);
                long length = header[4] | ((uint)header[5] << 8) | ((uint)header[6] << 16) | ((uint)header[7] << 24);
                bool pixels = type == "VP8 " || type == "VP8L" || type == "ALPH" || type == "ANMF";
                // The first bytes of a pixel chunk hold the dimensions
                file.Add(position, 8 + (pixels ? Math.Min(length, 24) : length));
                position += 8 + length + (length & 1);
            }
        }

        private static void ReadGif(Collector file)
        {
            var header = file.Peek(0, 13);
            if (header.Length < 13)
            {
                file.Add(0, header.Length);
                return;
            }
            long position = 13;
            if ((header[10] & 0x80) != 0)
                position += 3L << ((header[10] & 7) + 1);

            // Extension blocks up to the first image; the image data is not read
            while (true)
            {
                var block = file.Peek(position, 2);
                if (block.Length < 2 || block[0] != 0x21)
                    break;
                position += 2;
                while (true)
                {
                    var size = file.Peek(position, 1);
                    position++;
                    if (size.Length == 0 || size[0] == 0)
                        break;
                    position += size[0];
                }
            }
            file.Add(0, position);
        }

        private static void ReadBmp(Collector file)
        {
            var header = file.Peek(0, 14);
            // Bytes 10-13: where the pixels start
            long pixels = header.Length == 14
                ? header[10] | ((uint)header[11] << 8) | ((uint)header[12] << 16) | ((uint)header[13] << 24)
                : header.Length;
            file.Add(0, Math.Min(pixels, 4096));
        }
    }
}
