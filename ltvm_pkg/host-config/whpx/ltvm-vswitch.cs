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

    sealed class Port
    {
        public Socket Sock;
        public readonly object Tx = new object();
        public volatile bool Live = true;
    }

    static readonly object TableLock = new object();
    static volatile Port[] ports = new Port[0];
    static readonly Dictionary<ulong, Port> macs = new Dictionary<ulong, Port>();

    static ulong Mac(byte[] b, int o)
    {
        return ((ulong)b[o] << 40) | ((ulong)b[o + 1] << 32) | ((ulong)b[o + 2] << 24) |
               ((ulong)b[o + 3] << 16) | ((ulong)b[o + 4] << 8) | b[o + 5];
    }

    static void Send(Port p, byte[] buf, int off, int len)
    {
        if (!p.Live) return;
        try
        {
            lock (p.Tx)
            {
                while (len > 0)
                {
                    int n = p.Sock.Send(buf, off, len, SocketFlags.None);
                    if (n <= 0) { p.Live = false; return; }
                    off += n; len -= n;
                }
            }
        }
        catch (SocketException) { p.Live = false; }
        catch (ObjectDisposedException) { p.Live = false; }
    }

    static void Serve(object arg)
    {
        Port me = (Port)arg;
        byte[] buf = new byte[4 * MaxFrame];
        int have = 0;
        ulong lastSrc = ulong.MaxValue;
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
                    if (src != lastSrc || !flood)
                    {
                        lock (TableLock)
                        {
                            macs[src] = me;
                            lastSrc = src;
                            if (!flood && !macs.TryGetValue(Mac(buf, f), out dst)) flood = true;
                        }
                    }
                    if (flood)
                    {
                        Port[] all = ports;
                        for (int i = 0; i < all.Length; i++)
                            if (all[i] != me) Send(all[i], buf, off, 4 + len);
                    }
                    else if (dst != me)
                    {
                        Send(dst, buf, off, 4 + len);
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
        finally
        {
            me.Live = false;
            lock (TableLock)
            {
                List<Port> keep = new List<Port>(ports);
                keep.Remove(me);
                ports = keep.ToArray();
                List<ulong> gone = new List<ulong>();
                foreach (KeyValuePair<ulong, Port> kv in macs) if (kv.Value == me) gone.Add(kv.Key);
                foreach (ulong k in gone) macs.Remove(k);
            }
            try { me.Sock.Close(); } catch (Exception) { }
        }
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
        try { ls.Start(64); }
        catch (SocketException e)
        {
            Console.Error.WriteLine("cannot listen on 127.0.0.1:" + port + ": " + e.Message);
            return 1;
        }
        for (;;)
        {
            Socket s = ls.AcceptSocket();
            s.NoDelay = true;
            s.SendBufferSize = 1 << 20;
            s.ReceiveBufferSize = 1 << 20;
            Port p = new Port();
            p.Sock = s;
            lock (TableLock)
            {
                List<Port> all = new List<Port>(ports);
                all.Add(p);
                ports = all.ToArray();
            }
            Thread t = new Thread(Serve);
            t.IsBackground = true;
            t.Start(p);
        }
    }
}
