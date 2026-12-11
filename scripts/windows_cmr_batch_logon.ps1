if (-not ('CmrWindowsBatchLogon' -as [type])) {
    Add-Type -TypeDefinition @'
using System;
using System.ComponentModel;
using System.Runtime.InteropServices;
using System.Security.Principal;

public static class CmrWindowsBatchLogon
{
    [StructLayout(LayoutKind.Sequential)]
    private struct ObjectAttributes
    {
        public int Length;
        public IntPtr RootDirectory;
        public IntPtr ObjectName;
        public uint Attributes;
        public IntPtr SecurityDescriptor;
        public IntPtr SecurityQualityOfService;
    }

    [StructLayout(LayoutKind.Sequential)]
    private struct UnicodeString
    {
        public ushort Length;
        public ushort MaximumLength;
        public IntPtr Buffer;
    }

    [DllImport("advapi32.dll")]
    private static extern uint LsaOpenPolicy(IntPtr systemName, ref ObjectAttributes attributes,
        uint desiredAccess, out IntPtr policy);

    [DllImport("advapi32.dll")]
    private static extern uint LsaAddAccountRights(IntPtr policy, byte[] sid, UnicodeString[] rights, uint count);

    [DllImport("advapi32.dll")]
    private static extern uint LsaClose(IntPtr policy);

    [DllImport("advapi32.dll")]
    private static extern int LsaNtStatusToWinError(uint status);

    public static void Grant(SecurityIdentifier identity)
    {
        const uint createAccount = 0x10;
        const uint lookupNames = 0x800;
        const string privilege = "SeBatchLogonRight";
        var attributes = new ObjectAttributes { Length = Marshal.SizeOf(typeof(ObjectAttributes)) };
        var sid = new byte[identity.BinaryLength];
        identity.GetBinaryForm(sid, 0);
        IntPtr policy;
        Check(LsaOpenPolicy(IntPtr.Zero, ref attributes, createAccount | lookupNames, out policy));
        IntPtr buffer = IntPtr.Zero;
        try
        {
            buffer = Marshal.StringToHGlobalUni(privilege);
            var rights = new[] { new UnicodeString {
                Buffer = buffer, Length = (ushort)(privilege.Length * 2),
                MaximumLength = (ushort)((privilege.Length + 1) * 2)
            } };
            Check(LsaAddAccountRights(policy, sid, rights, 1));
        }
        finally
        {
            if (buffer != IntPtr.Zero) Marshal.FreeHGlobal(buffer);
            LsaClose(policy);
        }
    }

    private static void Check(uint status)
    {
        if (status != 0) throw new Win32Exception(LsaNtStatusToWinError(status));
    }
}
'@
}

function Enable-CmrPreviewBatchLogon([ValidateSet('cmr_prev_site','cmr_prev_collect')] [string]$Account) {
    $user = Get-LocalUser -Name $Account
    if ($user.Description -notmatch '^CMR Macro Preview (Website|Collector)$') {
        throw 'CMR Preview account identity does not match'
    }
    [CmrWindowsBatchLogon]::Grant($user.SID)
}
