// ltvm-vswitch: a learning Ethernet switch for QEMU "-netdev socket,connect=" peers.
// usage: ltvm-vswitch PORT   (listens on 127.0.0.1:PORT; each TCP peer is a switch port)
// Frames are QEMU's: a 4-byte big-endian length, then the Ethernet frame.
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Sockets;
using System.Threading;

public static class LtvmVswitch
{
    const int MaxFrame = 70000;
    const int MaxQueuedBytes = 4 << 20;
    const int MaxQueuedFrames = 256;
    const int RelayHello = 0x4c545652;
    static readonly byte[] RelayAck = { 0x4c, 0x54, 0x56, 0x41 };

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
            if (!p.Live || (frame != RelayAck && (p.Tx.Count >= MaxQueuedFrames ||
                p.QueuedBytes + frame.Length > MaxQueuedBytes)))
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
        bool first = true;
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
                    if (first && len == RelayHello)
                    {
                        Enqueue(me, RelayAck);
                        first = false;
                        off += 4;
                        continue;
                    }
                    first = false;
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

    public static int Main(string[] args)
    {
        int port;
        if (args.Length != 1 || !int.TryParse(args[0], out port))
        {
            Console.Error.WriteLine("usage: ltvm-vswitch PORT");
            return 2;
        }
        TcpListener ls = new TcpListener(IPAddress.Loopback, port);
        ls.ExclusiveAddressUse = true;
        try { ls.Start(64); }
        catch (SocketException e)
        {
            Console.Error.WriteLine("cannot listen on 127.0.0.1:" + port + ": " + e.Message);
            return 1;
        }
        Console.WriteLine("listening on " + ls.LocalEndpoint);
        for (;;)
        {
            Socket s = ls.AcceptSocket();
            s.NoDelay = true;
            s.SendBufferSize = 1 << 20;
            s.ReceiveBufferSize = 1 << 20;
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
    }
}
