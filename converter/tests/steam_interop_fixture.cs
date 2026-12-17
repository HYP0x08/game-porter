// Steamworks.NET-style C# for converter/tests/test_steam_il2cpp.py: the structs and functions the C test
// (steam_bridge_test.c) declares again in C. Written like Steamworks.NET's autogen files (types/, SteamStructs.cs,
// SteamCallbacks.cs, NativeMethods.cs); t_* functions are test functions, not Steam's.
using System.Runtime.InteropServices;
using IntPtr = System.IntPtr;

namespace Steamworks {
	public static class Constants {
		public const int k_iSteamUtilsCallbacks = 700;
		public const int k_iSteamUserStatsCallbacks = 1100;
		public const int k_cchNameMax = 128 + 1;  // a comment with a "quote" and // slashes
		public const int k_unEnumeratePublishedFilesMaxResults = 50;
		public const uint k_unMask = 0x10u << 2;
	}

	public enum EResult : int { k_EResultOK = 1 }
	public enum ESteamIPType : int { k_ESteamIPTypeIPv4 = 0 }
	public enum ESmall : byte { k_ESmallA = 1 }
	public enum ESteamPartyBeaconLocation { k_ESteamPartyBeaconLocationType_Invalid = 0 }

	[UnmanagedFunctionPointer(CallingConvention.Cdecl)]
	public delegate void SteamAPIWarningMessageHook_t(int nSeverity, System.Text.StringBuilder pchDebugText);

	[System.Serializable]
	[StructLayout(LayoutKind.Sequential, Pack = 4)]
	public struct CSteamID : System.IEquatable<CSteamID> {
		public static readonly CSteamID Nil = new CSteamID();
		public ulong m_SteamID;
		public CSteamID(ulong id) { m_SteamID = id; }
		public bool Equals(CSteamID other) { return m_SteamID == other.m_SteamID; }
	}

	[System.Serializable]
	public struct UGCHandle_t {
		public ulong m_UGCHandle;
		public override string ToString() { return m_UGCHandle.ToString(); }
	}

	public struct SteamAPICall_t { public ulong m_SteamAPICall; }
	public struct HSteamPipe { public int m_HSteamPipe; }
	public struct PublishedFileId_t { public ulong m_PublishedFileId; }

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct CallbackMsg_t {
		public int m_hSteamUser;
		public int m_iCallback;
		public IntPtr m_pubParam;
		public int m_cubParam;
	}

	[StructLayout(LayoutKind.Explicit, Pack = Packsize.value)]
	[CallbackIdentity(Constants.k_iSteamUserStatsCallbacks + 1)]
	public struct UserStatsReceived_t {
		public const int k_iCallback = Constants.k_iSteamUserStatsCallbacks + 1;
		[FieldOffset(0)]
		public ulong m_nGameID;
		[FieldOffset(8)]
		public EResult m_eResult;
		[FieldOffset(12)]
		public CSteamID m_steamIDUser;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct SteamAPICallCompleted_t {
		public const int k_iCallback = Constants.k_iSteamUtilsCallbacks + 3;
		public SteamAPICall_t m_hAsyncCall;
		public int m_iCallback;
		public uint m_cubParam;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct LeaderboardScoreUploaded_t {
		public const int k_iCallback = Constants.k_iSteamUserStatsCallbacks + 6;
		public byte m_bSuccess;
		public ulong m_hSteamLeaderboard;
		public int m_nScore;
		public byte m_bScoreChanged;
		public int m_nGlobalRankNew;
		public int m_nGlobalRankPrevious;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct LeaderboardEntry_t {
		public CSteamID m_steamIDUser;
		public int m_nGlobalRank;
		public int m_nScore;
		public int m_cDetails;
		public UGCHandle_t m_hUGC;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct SteamPartyBeaconLocation_t {
		public ESteamPartyBeaconLocation m_eType;
		public ulong m_ulLocationID;
	}

	[StructLayout(LayoutKind.Sequential, Pack = 1)]
	public struct SteamIPAddress_t {
		private long m_ip0;
		private long m_ip1;
		private ESteamIPType m_eType;
		public SteamIPAddress_t(long a) { m_ip0 = a; m_ip1 = 0; m_eType = 0; }
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct Hfa_t {
		public float x, y;
	}

	// Nested structs, arrays of them, bools, a byte-array "string" and a fixed string.
	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct Inner_t {
		public int m_a;
		public ulong m_b;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct Outer_t {
		public const int k_iCallback = Constants.k_iSteamUserStatsCallbacks + 50;
		public byte m_c;
		public Inner_t m_in;
		[MarshalAs(UnmanagedType.ByValArray, SizeConst = 3)]
		public Inner_t[] m_arr;
		[MarshalAs(UnmanagedType.I1)]
		public bool m_flag;
		public ESmall m_small;
		[MarshalAs(UnmanagedType.ByValArray, SizeConst = Constants.k_cchNameMax)]
		private byte[] m_rgchName_;
		public string m_rgchName {
			get { return InteropHelp.ByteArrayToStringUTF8(m_rgchName_); }
			set { InteropHelp.StringToByteArrayUTF8(value, m_rgchName_, Constants.k_cchNameMax); }
		}
		public double m_d;
		[MarshalAs(UnmanagedType.ByValTStr, SizeConst = 7)]
		public string m_tail;
		public bool m_wide;
		public ulong m_last;
	}

	[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
	public struct RemoteStorageEnumerateUserSubscribedFilesResult_t {
		public const int k_iCallback = Constants.k_iSteamUserStatsCallbacks + 51;
		public EResult m_eResult;
		public int m_nResultsReturned;
		public int m_nTotalResultCount;
		[MarshalAs(UnmanagedType.ByValArray, SizeConst = Constants.k_unEnumeratePublishedFilesMaxResults)]
		public PublishedFileId_t[] m_rgPublishedFileId;
		[MarshalAs(UnmanagedType.ByValArray, SizeConst = Constants.k_unEnumeratePublishedFilesMaxResults)]
		public uint[] m_rgRTimeSubscribed;
	}

	public static class Packsize {
		public const int value = 8;
		[StructLayout(LayoutKind.Sequential, Pack = Packsize.value)]
		struct ValvePackingSentinel_t {
			uint m_u32;
			ulong m_u64;
			ushort m_u16;
			double m_d;
		};
	}

	[System.Security.SuppressUnmanagedCodeSecurity()]
	internal static class NativeMethods {
		internal const string NativeLibraryName = "steam_api64";

		[DllImport(NativeLibraryName, EntryPoint = "t_float", CallingConvention = CallingConvention.Cdecl)]
		public static extern float t_float(IntPtr self, InteropHelp.UTF8StringHandle pchName, float flValue, double dValue, [MarshalAs(UnmanagedType.I1)] bool bFlag);

		[DllImport(NativeLibraryName, EntryPoint = "t_many", CallingConvention = CallingConvention.Cdecl)]
		public static extern ulong t_many(IntPtr self, ulong a, uint b, byte c, short d, ulong e, uint f, [MarshalAs(UnmanagedType.I1)] bool g, float h, ulong i, ushort j, sbyte k, int l);

		[DllImport(NativeLibraryName, EntryPoint = "t_beacon", CallingConvention = CallingConvention.Cdecl)]
		[return: MarshalAs(UnmanagedType.I1)]
		public static extern bool t_beacon(IntPtr self, SteamPartyBeaconLocation_t loc, int x);

		[DllImport(NativeLibraryName, EntryPoint = "t_ip", CallingConvention = CallingConvention.Cdecl)]
		public static extern SteamIPAddress_t t_ip(IntPtr self, uint n);

		[DllImport(NativeLibraryName, EntryPoint = "t_entry", CallingConvention = CallingConvention.Cdecl)]
		[return: MarshalAs(UnmanagedType.I1)]
		public static extern bool t_entry(IntPtr self, ulong hEntries, int index, out LeaderboardEntry_t pEntry, [In, Out] int[] pDetails, int cDetailsMax);

		[DllImport(NativeLibraryName, EntryPoint = "t_hfa", CallingConvention = CallingConvention.Cdecl)]
		public static extern Hfa_t t_hfa(IntPtr self, Hfa_t v, float scale);

		[DllImport(NativeLibraryName, EntryPoint = "t_s8", CallingConvention = CallingConvention.Cdecl)]
		public static extern int t_s8(sbyte v, ESmall e, CSteamID id);

		[DllImport(NativeLibraryName, EntryPoint = "SteamAPI_ManualDispatch_GetNextCallback", CallingConvention = CallingConvention.Cdecl)]
		[return: MarshalAs(UnmanagedType.I1)]
		public static extern bool SteamAPI_ManualDispatch_GetNextCallback(HSteamPipe hSteamPipe, IntPtr pCallbackMsg);

		[DllImport(NativeLibraryName, EntryPoint = "SteamAPI_ManualDispatch_GetAPICallResult", CallingConvention = CallingConvention.Cdecl)]
		[return: MarshalAs(UnmanagedType.I1)]
		public static extern bool SteamAPI_ManualDispatch_GetAPICallResult(HSteamPipe hSteamPipe, SteamAPICall_t hSteamAPICall, IntPtr pCallback, int cubCallback, int iCallbackExpected, out bool pbFailed);

		[DllImport(NativeLibraryName, EntryPoint = "SteamAPI_ISteamUtils_SetWarningMessageHook", CallingConvention = CallingConvention.Cdecl)]
		public static extern void ISteamUtils_SetWarningMessageHook(IntPtr instancePtr, SteamAPIWarningMessageHook_t pFunction);

		[DllImport(NativeLibraryName, EntryPoint = "t_other_cb", CallingConvention = CallingConvention.Cdecl)]
		public static extern void t_other_cb(IntPtr instancePtr, SteamAPIWarningMessageHook_t pFunction, IntPtr m_pfnPreMinidumpCallback);

		[DllImport(NativeLibraryName, EntryPoint = "SteamAPI_RegisterCallback", CallingConvention = CallingConvention.Cdecl)]
		public static extern void SteamAPI_RegisterCallback(IntPtr pCallback, int iCallback);

		[DllImport(NativeLibraryName, EntryPoint = "t_refused", CallingConvention = CallingConvention.Cdecl)]
		public static extern int t_refused(IntPtr instancePtr, uint unIP, IntPtr pRequestServersResponse);

		[DllImport(NativeLibraryName, EntryPoint = "t_array", CallingConvention = CallingConvention.Cdecl)]
		public static extern int t_array(IntPtr instancePtr, [In, Out] SteamPartyBeaconLocation_t[] pLocationList, uint uMaxNumLocations);

		[DllImport("sdkencryptedappticket64", CallingConvention = CallingConvention.Cdecl)]
		public static extern int SteamEncryptedAppTicket_Other(IntPtr p);
	}
}
