// Windows operations for ltvm. Built with Windows PowerShell's C# compiler.
using System;
using System.ComponentModel;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;

internal static class LtvmWhpxHost
{
    private const uint CopyFileFailIfExists = 0x00000001;
    private const uint CopyFileEnableSparseCopy = 0x20000000;

    [StructLayout(LayoutKind.Sequential)]
    private struct CopyParameters
    {
        public uint Size;
        public uint Flags;
        public IntPtr Cancel;
        public IntPtr ProgressRoutine;
        public IntPtr CallbackContext;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct PerformanceInformation
    {
        public uint Size;
        public UIntPtr CommitTotal;
        public UIntPtr CommitLimit;
        public UIntPtr CommitPeak;
        public UIntPtr PhysicalTotal;
        public UIntPtr PhysicalAvailable;
        public UIntPtr SystemCache;
        public UIntPtr KernelTotal;
        public UIntPtr KernelPaged;
        public UIntPtr KernelNonpaged;
        public UIntPtr PageSize;
        public uint HandleCount;
        public uint ProcessCount;
        public uint ThreadCount;
    }

    [DllImport("kernel32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    private static extern int CopyFile2(string source, string destination,
                                        ref CopyParameters parameters);

    [DllImport("psapi.dll", SetLastError = true)]
    private static extern bool GetPerformanceInfo(
        out PerformanceInformation info, uint size);

    private static void Copy(string source, string destination)
    {
        CopyParameters args = new CopyParameters();
        args.Size = (uint)Marshal.SizeOf(typeof(CopyParameters));
        args.Flags = CopyFileFailIfExists;
        if ((File.GetAttributes(source) & FileAttributes.SparseFile) != 0)
            args.Flags |= CopyFileEnableSparseCopy;
        Marshal.ThrowExceptionForHR(CopyFile2(source, destination, ref args));
    }

    private static void Commit()
    {
        PerformanceInformation info;
        uint size = (uint)Marshal.SizeOf(typeof(PerformanceInformation));
        if (!GetPerformanceInfo(out info, size))
            throw new Win32Exception(Marshal.GetLastWin32Error());

        ulong pageKiB = info.PageSize.ToUInt64() / 1024;
        ulong limit = info.CommitLimit.ToUInt64();
        ulong free = limit - Math.Min(limit, info.CommitTotal.ToUInt64());
        Console.WriteLine("{0} {1} {2} {3}", free * pageKiB,
                          limit * pageKiB,
                          info.PhysicalAvailable.ToUInt64() * pageKiB,
                          info.PhysicalTotal.ToUInt64() * pageKiB);
    }

    private static void SetAffinity(int pid, ulong mask)
    {
        using (Process process = Process.GetProcessById(pid))
            process.ProcessorAffinity = new IntPtr(unchecked((long)mask));
    }

    private static int Main(string[] args)
    {
        try
        {
            if (args.Length == 1 && args[0] == "commit")
                Commit();
            else if (args.Length == 3 && args[0] == "copy")
                Copy(args[1], args[2]);
            else if (args.Length == 3 && args[0] == "affinity")
                SetAffinity(int.Parse(args[1], CultureInfo.InvariantCulture),
                            ulong.Parse(args[2], NumberStyles.HexNumber,
                                        CultureInfo.InvariantCulture));
            else
                throw new ArgumentException(
                    "Expected commit, copy SOURCE DESTINATION, or affinity PID HEX_MASK");
            return 0;
        }
        catch (Exception e)
        {
            Console.Error.WriteLine(e.Message);
            return 1;
        }
    }
}
