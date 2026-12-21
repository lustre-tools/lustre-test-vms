// ltvm-vswitch: a learning switch for Windows QEMU and the WSL TAP relay.
// usage: ltvm-vswitch PORT GUEST_SOCKET RELAY_KEY_FILE REVISION
// Frames are QEMU's: a 4-byte big-endian length, then the Ethernet frame.
using System;
using System.Collections.Generic;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Security.AccessControl;
using System.Security.Cryptography;
using System.Security.Principal;
using System.Text;
using System.Threading;

public static class LtvmVswitch
{
    const int MaxFrame = 70000;
    const int MaxQueuedBytes = 4 << 20;
    const int MaxQueuedFrames = 256;
    const int NonceSize = 32;
    static readonly byte[] RelayAck = { 0x4c, 0x54, 0x56, 0x41 };

    sealed class UnixAddress : EndPoint
    {
        readonly byte[] path;

        public UnixAddress(string name) { path = Encoding.UTF8.GetBytes(name); }
        public override AddressFamily AddressFamily { get { return AddressFamily.Unix; } }

        public override SocketAddress Serialize()
        {
            SocketAddress addr = new SocketAddress(AddressFamily.Unix, 110);
            if (path.Length >= 108) throw new IOException("guest socket path is too long");
            for (int i = 0; i < path.Length; i++) addr[i + 2] = path[i];
            return addr;
        }

        public override EndPoint Create(SocketAddress addr) { return this; }
    }

    sealed class Port
    {
        public readonly Socket Sock;
        public readonly Queue<byte[]> Tx = new Queue<byte[]>();
        public int QueuedBytes;
        public volatile bool Live = true;

        public Port(Socket sock)
        {
            Sock = sock;
        }
    }

    static readonly object TableLock = new object();
    static volatile Port[] ports = new Port[0];
    static readonly Dictionary<ulong, Port> macs = new Dictionary<ulong, Port>();

    static ulong Mac(byte[] b, int o)
    {
        return ((ulong)b[o] << 40) | ((ulong)b[o + 1] << 32) | ((ulong)b[o + 2] << 24) |
               ((ulong)b[o + 3] << 16) | ((ulong)b[o + 4] << 8) | b[o + 5];
    }

    static void Enqueue(Port p, byte[] frame)
    {
        lock (p.Tx)
        {
            if (!p.Live || p.Tx.Count >= MaxQueuedFrames ||
                p.QueuedBytes + frame.Length > MaxQueuedBytes)
                return;
            p.Tx.Enqueue(frame);
            p.QueuedBytes += frame.Length;
            Monitor.Pulse(p.Tx);
        }
    }

    static void ClosePort(Port p)
    {
        lock (TableLock)
        {
            if (!p.Live) return;
            p.Live = false;
            List<Port> keep = new List<Port>(ports);
            keep.Remove(p);
            ports = keep.ToArray();
            List<ulong> gone = new List<ulong>();
            foreach (KeyValuePair<ulong, Port> kv in macs)
                if (kv.Value == p) gone.Add(kv.Key);
            foreach (ulong k in gone) macs.Remove(k);
        }
        lock (p.Tx)
        {
            p.Tx.Clear();
            p.QueuedBytes = 0;
            Monitor.Pulse(p.Tx);
        }
        p.Sock.Close();
    }

    static void WritePort(object arg)
    {
        Port p = (Port)arg;
        try
        {
            for (;;)
            {
                byte[] frame;
                lock (p.Tx)
                {
                    while (p.Live && p.Tx.Count == 0)
                        Monitor.Wait(p.Tx);
                    if (!p.Live) return;
                    frame = p.Tx.Dequeue();
                    p.QueuedBytes -= frame.Length;
                }
                int sent = 0;
                while (sent < frame.Length)
                {
                    int n = p.Sock.Send(frame, sent, frame.Length - sent, SocketFlags.None);
                    if (n <= 0) return;
                    sent += n;
                }
            }
        }
        catch (SocketException) { }
        catch (ObjectDisposedException) { }
        finally { ClosePort(p); }
    }

    static void Serve(object arg)
    {
        Port me = (Port)arg;
        byte[] buf = new byte[4 * MaxFrame];
        int have = 0;
        try
        {
            for (;;)
            {
                int n = me.Sock.Receive(buf, have, buf.Length - have, SocketFlags.None);
                if (n <= 0) break;
                have += n;
                int off = 0;
                while (have - off >= 4)
                {
                    int len = (buf[off] << 24) | (buf[off + 1] << 16) | (buf[off + 2] << 8) | buf[off + 3];
                    if (len > MaxFrame || len < 14) return;
                    if (have - off < 4 + len) break;
                    int f = off + 4;
                    ulong src = Mac(buf, f + 6);
                    Port dst = null;
                    bool flood = (buf[f] & 1) != 0;
                    lock (TableLock)
                    {
                        if (!me.Live) return;
                        macs[src] = me;
                        if (!flood && !macs.TryGetValue(Mac(buf, f), out dst)) flood = true;
                    }
                    if (dst == me)
                    {
                        off += 4 + len;
                        continue;
                    }
                    byte[] frame = new byte[4 + len];
                    Buffer.BlockCopy(buf, off, frame, 0, frame.Length);
                    if (flood)
                    {
                        Port[] all = ports;
                        for (int i = 0; i < all.Length; i++)
                            if (all[i] != me) Enqueue(all[i], frame);
                    }
                    else
                    {
                        Enqueue(dst, frame);
                    }
                    off += 4 + len;
                }
                if (off > 0)
                {
                    Buffer.BlockCopy(buf, off, buf, 0, have - off);
                    have -= off;
                }
            }
        }
        catch (SocketException) { }
        catch (ObjectDisposedException) { }
        finally { ClosePort(me); }
    }

    static void AddPort(Socket s)
    {
        Port p = new Port(s);
        lock (TableLock)
        {
            List<Port> all = new List<Port>(ports);
            all.Add(p);
            ports = all.ToArray();
        }
        try
        {
            new Thread(WritePort) { IsBackground = true }.Start(p);
            new Thread(Serve) { IsBackground = true }.Start(p);
        }
        catch (SystemException e)
        {
            Console.Error.WriteLine("cannot start switch port: " + e.Message);
            ClosePort(p);
        }
    }

    static bool ReceiveExact(Socket s, byte[] buf, int off, int len)
    {
        while (len > 0)
        {
            int n = s.Receive(buf, off, len, SocketFlags.None);
            if (n <= 0) return false;
            off += n;
            len -= n;
        }
        return true;
    }

    static bool SendExact(Socket s, byte[] buf, int len)
    {
        int off = 0;
        while (off < len)
        {
            int n = s.Send(buf, off, len - off, SocketFlags.None);
            if (n <= 0) return false;
            off += n;
        }
        return true;
    }

    static bool AuthenticateRelay(Socket s, byte[] key, byte[] revision)
    {
        s.SendTimeout = 1000;
        s.ReceiveTimeout = 1000;
        byte[] challenge = new byte[1 + 2 * NonceSize + revision.Length];
        Buffer.BlockCopy(revision, 0, challenge, 1 + 2 * NonceSize, revision.Length);
        if (!ReceiveExact(s, challenge, 1, NonceSize)) return false;
        byte[] reply = new byte[2 * NonceSize];
        using (RandomNumberGenerator random = RandomNumberGenerator.Create())
            random.GetBytes(reply);
        Buffer.BlockCopy(reply, 0, challenge, 1 + NonceSize, NonceSize);
        using (HMACSHA256 mac = new HMACSHA256(key))
        {
            challenge[0] = (byte)'S';
            Buffer.BlockCopy(mac.ComputeHash(challenge), 0, reply, NonceSize, NonceSize);
            if (!SendExact(s, reply, reply.Length)) return false;
            if (!ReceiveExact(s, reply, 0, NonceSize)) return false;
            challenge[0] = (byte)'R';
            byte[] expected = mac.ComputeHash(challenge);
            int different = 0;
            for (int i = 0; i < expected.Length; i++) different |= expected[i] ^ reply[i];
            if (different != 0 || !SendExact(s, RelayAck, RelayAck.Length)) return false;
        }
        s.SendTimeout = 0;
        s.ReceiveTimeout = 0;
        return true;
    }

    static void AcceptRelays(TcpListener listener, byte[] key, byte[] revision)
    {
        for (;;)
        {
            Socket s = listener.AcceptSocket();
            bool accepted = false;
            try
            {
                s.NoDelay = true;
                s.SendBufferSize = 1 << 20;
                s.ReceiveBufferSize = 1 << 20;
                accepted = AuthenticateRelay(s, key, revision);
                if (accepted) AddPort(s);
            }
            catch (SocketException) { }
            finally
            {
                if (!accepted) s.Close();
            }
        }
    }

    static Socket GuestListener(string path)
    {
        SecurityIdentifier sid = WindowsIdentity.GetCurrent().User;
        DirectorySecurity acl = new DirectorySecurity();
        acl.SetAccessRuleProtection(true, false);
        acl.AddAccessRule(new FileSystemAccessRule(
            sid, FileSystemRights.FullControl,
            InheritanceFlags.ContainerInherit | InheritanceFlags.ObjectInherit,
            PropagationFlags.None, AccessControlType.Allow));
        DirectoryInfo dir = Directory.CreateDirectory(Path.GetDirectoryName(path), acl);
        if ((dir.Attributes & FileAttributes.ReparsePoint) != 0)
            throw new IOException("guest socket directory is a reparse point");
        if (!sid.Equals(dir.GetAccessControl().GetOwner(typeof(SecurityIdentifier))))
            throw new IOException("guest socket directory is owned by another Windows account");
        dir.SetAccessControl(acl);
        File.Delete(path);
        Socket guest = new Socket(AddressFamily.Unix, SocketType.Stream, ProtocolType.Unspecified);
        guest.Bind(new UnixAddress(path));
        guest.Listen(64);
        return guest;
    }

    static int RunUplink(int port)
    {
        using (TcpClient client = new TcpClient(AddressFamily.InterNetwork))
        {
            client.Connect(IPAddress.Loopback, port);
            client.NoDelay = true;
            NetworkStream network = client.GetStream();
            Thread send = new Thread(delegate()
            {
                try
                {
                    Console.OpenStandardInput().CopyTo(network, 256 * 1024);
                }
                catch (IOException) { }
                catch (ObjectDisposedException) { }
                finally { client.Close(); }
            });
            send.IsBackground = true;
            send.Start();
            try
            {
                network.CopyTo(Console.OpenStandardOutput(), 256 * 1024);
            }
            catch (IOException) { }
            catch (ObjectDisposedException) { }
        }
        return 0;
    }

    public static int Main(string[] args)
    {
        int port;
        if (args.Length == 2 && args[0] == "--stdio-uplink" &&
            int.TryParse(args[1], out port) && port > 0 && port <= 65535)
        {
            try { return RunUplink(port); }
            catch (SocketException e)
            {
                Console.Error.WriteLine("cannot connect uplink: " + e.Message);
                return 1;
            }
        }
#if LTVM_TEST_TCP
        if (args.Length == 1 && int.TryParse(args[0], out port))
        {
            TcpListener test = new TcpListener(IPAddress.Loopback, port);
            test.Start(64);
            Console.WriteLine("listening on " + test.LocalEndpoint);
            for (;;) AddPort(test.AcceptSocket());
        }
#endif
        if (args.Length != 4 || !int.TryParse(args[0], out port) || args[3].Length != 16)
        {
            Console.Error.WriteLine("usage: ltvm-vswitch PORT GUEST_SOCKET RELAY_KEY_FILE REVISION");
            return 2;
        }
        try
        {
            byte[] key = File.ReadAllBytes(args[2]);
            byte[] revision = Encoding.ASCII.GetBytes(args[3]);
            if (key.Length != NonceSize) throw new IOException("invalid relay key length");
            TcpListener relay = new TcpListener(IPAddress.Loopback, port);
            relay.ExclusiveAddressUse = true;
            relay.Start(64);
            using (Socket guest = GuestListener(args[1]))
            {
                Console.WriteLine("listening on " + relay.LocalEndpoint);
                Thread worker = new Thread(delegate() { AcceptRelays(relay, key, revision); });
                worker.IsBackground = true;
                worker.Start();
                for (;;) AddPort(guest.Accept());
            }
        }
        catch (SystemException e)
        {
            Console.Error.WriteLine("cannot start switch: " + e.Message);
            return 1;
        }
    }
}
