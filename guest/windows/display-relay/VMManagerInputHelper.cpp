/*
 * VMManager same-console input helper.
 *
 * Runs in the logged-in Windows console session, reads fixed-size input events
 * from org.vmmanager.display.0, and injects them into the IddCx desktop. This
 * prototype intentionally does not cross Winlogon/UAC secure-desktop boundaries;
 * VNC/SPICE remains the recovery path for those screens.
 *
 * The VirtIO serial interface definitions are from kvm-guest-drivers-windows
 * (BSD-3-Clause, Copyright Red Hat, Inc.).
 */

#define WIN32_LEAN_AND_MEAN
#define NOMINMAX
#include <windows.h>
#include <setupapi.h>
#include <winioctl.h>

#include <algorithm>
#include <array>
#include <climits>
#include <cstdint>
#include <cstdlib>
#include <cstdio>
#include <cstring>
#include <string>
#include <vector>

#include "vhf/VMManagerVhf.h"

#pragma comment(lib, "Setupapi.lib")
#pragma comment(lib, "User32.lib")

namespace
{
    const GUID GUID_VIOSERIAL_PORT = {
        0x6fde7521, 0x1b65, 0x48ae,
        {0xb6, 0x28, 0x80, 0xbe, 0x62, 0x01, 0x60, 0x26}
    };

    constexpr DWORD IOCTL_GET_INFORMATION =
        CTL_CODE(FILE_DEVICE_UNKNOWN, 0x800, METHOD_OUT_DIRECT, FILE_ANY_ACCESS);
    constexpr char kPortName[] = "org.vmmanager.display.0";
    constexpr char kMagic[] = {'V', 'M', 'I', '1'};
    constexpr uint16_t kVersion = 1;

    enum class MessageType : uint16_t
    {
        Key = 1,
        Pointer = 2,
        Button = 3,
        Wheel = 4,
        ReleaseAll = 5,
        Ping = 6,
        Mode = 7,
    };

#pragma pack(push, 1)
    struct InputMessage
    {
        char Magic[4];
        uint16_t Version;
        MessageType Type;
        int32_t A;
        int32_t B;
        int32_t C;
        int32_t D;
    };
#pragma pack(pop)

    static_assert(sizeof(InputMessage) == 24);

    struct VirtioPortInfo
    {
        UINT Id;
        BOOLEAN OutVqFull;
        BOOLEAN HostConnected;
        BOOLEAN GuestConnected;
        CHAR Name[1];
    };

    struct DisplayGeometry
    {
        LONG Left = 0;
        LONG Top = 0;
        LONG Width = 0;
        LONG Height = 0;
        LONG VirtualLeft = 0;
        LONG VirtualTop = 0;
        LONG VirtualWidth = 0;
        LONG VirtualHeight = 0;

        bool Valid() const
        {
            return Width > 0 && Height > 0 && VirtualWidth > 1 && VirtualHeight > 1;
        }
    };

    void WriteStatus(const char* Status, DWORD Error = ERROR_SUCCESS)
    {
        CreateDirectoryW(L"C:\\ProgramData\\VMManagerIddCx", nullptr);
        FILE* File = nullptr;
        if (_wfopen_s(
                &File,
                L"C:\\ProgramData\\VMManagerIddCx\\input-status.txt",
                L"wb") == 0 && File != nullptr)
        {
            fprintf(File, "%s\r\nerror=%lu\r\n", Status, Error);
            fclose(File);
        }
    }

    void WriteModeStatus(
        DWORD Width,
        DWORD Height,
        DWORD Refresh,
        LONG ModeResult,
        LONG TopologyResult)
    {
        CreateDirectoryW(L"C:\\ProgramData\\VMManagerIddCx", nullptr);
        FILE* File = nullptr;
        if (_wfopen_s(
                &File,
                L"C:\\ProgramData\\VMManagerIddCx\\mode-status.txt",
                L"wb") == 0 && File != nullptr)
        {
            fprintf(
                File,
                "%lux%lu@%lu\r\nmode=%ld\r\ntopology=%ld\r\n",
                Width,
                Height,
                Refresh,
                ModeResult,
                TopologyResult);
            for (DWORD Index = 0;; ++Index)
            {
                DISPLAY_DEVICEW Device = {};
                Device.cb = sizeof(Device);
                if (!EnumDisplayDevicesW(nullptr, Index, &Device, 0))
                {
                    break;
                }
                DEVMODEW Mode = {};
                Mode.dmSize = sizeof(Mode);
                if (!EnumDisplaySettingsExW(
                        Device.DeviceName, ENUM_CURRENT_SETTINGS, &Mode, 0))
                {
                    continue;
                }
                fprintf(
                    File,
                    "display=%ls name=%ls flags=0x%lx primary=%u pos=%ld,%ld size=%lux%lu@%lu\r\n",
                    Device.DeviceName,
                    Device.DeviceString,
                    Device.StateFlags,
                    (Device.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE) != 0,
                    Mode.dmPosition.x,
                    Mode.dmPosition.y,
                    Mode.dmPelsWidth,
                    Mode.dmPelsHeight,
                    Mode.dmDisplayFrequency);
            }
            fclose(File);
        }
    }

    std::wstring InterfacePath(HDEVINFO Devices, SP_DEVICE_INTERFACE_DATA& Interface)
    {
        DWORD Required = 0;
        SetupDiGetDeviceInterfaceDetailW(Devices, &Interface, nullptr, 0, &Required, nullptr);
        if (Required == 0)
        {
            return {};
        }
        std::vector<BYTE> Storage(Required);
        auto* Detail = reinterpret_cast<SP_DEVICE_INTERFACE_DETAIL_DATA_W*>(Storage.data());
        Detail->cbSize = sizeof(*Detail);
        if (!SetupDiGetDeviceInterfaceDetailW(
                Devices, &Interface, Detail, Required, nullptr, nullptr))
        {
            return {};
        }
        return Detail->DevicePath;
    }

    HANDLE OpenControlPort()
    {
        HDEVINFO Devices = SetupDiGetClassDevsW(
            &GUID_VIOSERIAL_PORT,
            nullptr,
            nullptr,
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE);
        if (Devices == INVALID_HANDLE_VALUE)
        {
            return INVALID_HANDLE_VALUE;
        }

        HANDLE Match = INVALID_HANDLE_VALUE;
        for (DWORD Index = 0;; ++Index)
        {
            SP_DEVICE_INTERFACE_DATA Interface = {};
            Interface.cbSize = sizeof(Interface);
            if (!SetupDiEnumDeviceInterfaces(
                    Devices, nullptr, &GUID_VIOSERIAL_PORT, Index, &Interface))
            {
                break;
            }

            const std::wstring Path = InterfacePath(Devices, Interface);
            if (Path.empty())
            {
                continue;
            }
            HANDLE Port = CreateFileW(
                Path.c_str(),
                GENERIC_READ | GENERIC_WRITE,
                0,
                nullptr,
                OPEN_EXISTING,
                FILE_ATTRIBUTE_NORMAL,
                nullptr);
            if (Port == INVALID_HANDLE_VALUE)
            {
                continue;
            }

            std::array<BYTE, 512> Buffer = {};
            DWORD Returned = 0;
            if (DeviceIoControl(
                    Port,
                    IOCTL_GET_INFORMATION,
                    nullptr,
                    0,
                    Buffer.data(),
                    static_cast<DWORD>(Buffer.size()),
                    &Returned,
                    nullptr) &&
                Returned >= offsetof(VirtioPortInfo, Name) + sizeof(kPortName))
            {
                const auto* Info = reinterpret_cast<const VirtioPortInfo*>(Buffer.data());
                const size_t Capacity = Returned - offsetof(VirtioPortInfo, Name);
                if (strnlen_s(Info->Name, Capacity) < Capacity &&
                    strcmp(Info->Name, kPortName) == 0)
                {
                    Match = Port;
                    break;
                }
            }
            CloseHandle(Port);
        }
        SetupDiDestroyDeviceInfoList(Devices);
        return Match;
    }

    HANDLE OpenVhfDevice()
    {
        HDEVINFO Devices = SetupDiGetClassDevsW(
            &GUID_DEVINTERFACE_VMMANAGER_VHF,
            nullptr,
            nullptr,
            DIGCF_PRESENT | DIGCF_DEVICEINTERFACE);
        if (Devices == INVALID_HANDLE_VALUE) return INVALID_HANDLE_VALUE;
        HANDLE Match = INVALID_HANDLE_VALUE;
        for (DWORD Index = 0;; ++Index)
        {
            SP_DEVICE_INTERFACE_DATA Interface = {};
            Interface.cbSize = sizeof(Interface);
            if (!SetupDiEnumDeviceInterfaces(
                    Devices, nullptr, &GUID_DEVINTERFACE_VMMANAGER_VHF,
                    Index, &Interface)) break;
            const std::wstring Path = InterfacePath(Devices, Interface);
            if (Path.empty()) continue;
            Match = CreateFileW(
                Path.c_str(), GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                nullptr, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, nullptr);
            if (Match != INVALID_HANDLE_VALUE) break;
        }
        SetupDiDestroyDeviceInfoList(Devices);
        return Match;
    }

    UCHAR ModifierForScanCode(uint16_t Code)
    {
        switch (Code)
        {
        case 0x01d: return 1u << 0; // left control
        case 0x02a: return 1u << 1; // left shift
        case 0x038: return 1u << 2; // left alt
        case 0x15b: return 1u << 3; // left GUI
        case 0x11d: return 1u << 4; // right control
        case 0x036: return 1u << 5; // right shift
        case 0x138: return 1u << 6; // right alt
        case 0x15c: return 1u << 7; // right GUI
        default: return 0;
        }
    }

    UCHAR UsageForScanCode(uint16_t Code)
    {
        switch (Code)
        {
        case 0x001: return 0x29; // Escape
        case 0x002: return 0x1e; case 0x003: return 0x1f;
        case 0x004: return 0x20; case 0x005: return 0x21;
        case 0x006: return 0x22; case 0x007: return 0x23;
        case 0x008: return 0x24; case 0x009: return 0x25;
        case 0x00a: return 0x26; case 0x00b: return 0x27;
        case 0x00c: return 0x2d; case 0x00d: return 0x2e;
        case 0x00e: return 0x2a; case 0x00f: return 0x2b;
        case 0x010: return 0x14; case 0x011: return 0x1a;
        case 0x012: return 0x08; case 0x013: return 0x15;
        case 0x014: return 0x17; case 0x015: return 0x1c;
        case 0x016: return 0x18; case 0x017: return 0x0c;
        case 0x018: return 0x12; case 0x019: return 0x13;
        case 0x01a: return 0x2f; case 0x01b: return 0x30;
        case 0x01c: return 0x28;
        case 0x01e: return 0x04; case 0x01f: return 0x16;
        case 0x020: return 0x07; case 0x021: return 0x09;
        case 0x022: return 0x0a; case 0x023: return 0x0b;
        case 0x024: return 0x0d; case 0x025: return 0x0e;
        case 0x026: return 0x0f; case 0x027: return 0x33;
        case 0x028: return 0x34; case 0x029: return 0x35;
        case 0x02b: return 0x31;
        case 0x02c: return 0x1d; case 0x02d: return 0x1b;
        case 0x02e: return 0x06; case 0x02f: return 0x19;
        case 0x030: return 0x05; case 0x031: return 0x11;
        case 0x032: return 0x10; case 0x033: return 0x36;
        case 0x034: return 0x37; case 0x035: return 0x38;
        case 0x037: return 0x55; case 0x039: return 0x2c;
        case 0x03a: return 0x39;
        case 0x03b: return 0x3a; case 0x03c: return 0x3b;
        case 0x03d: return 0x3c; case 0x03e: return 0x3d;
        case 0x03f: return 0x3e; case 0x040: return 0x3f;
        case 0x041: return 0x40; case 0x042: return 0x41;
        case 0x043: return 0x42; case 0x044: return 0x43;
        case 0x057: return 0x44; case 0x058: return 0x45;
        case 0x11c: return 0x58; case 0x135: return 0x54;
        case 0x147: return 0x4a; case 0x148: return 0x52;
        case 0x149: return 0x4b; case 0x14b: return 0x50;
        case 0x14d: return 0x4f; case 0x14f: return 0x4d;
        case 0x150: return 0x51; case 0x151: return 0x4e;
        case 0x152: return 0x49; case 0x153: return 0x4c;
        default: return 0;
        }
    }

    class VhfInput
    {
    public:
        bool Available()
        {
            if (Device == INVALID_HANDLE_VALUE) Device = OpenVhfDevice();
            return Device != INVALID_HANDLE_VALUE;
        }

        bool SendKey(uint16_t Code, bool Down)
        {
            const UCHAR Modifier = ModifierForScanCode(Code);
            if (Modifier != 0)
            {
                if (Down) Keyboard.Modifiers |= Modifier;
                else Keyboard.Modifiers &= ~Modifier;
            }
            else
            {
                const UCHAR Usage = UsageForScanCode(Code);
                if (Usage == 0) return false;
                auto Found = std::find(
                    std::begin(Keyboard.Keys), std::end(Keyboard.Keys), Usage);
                if (Down && Found == std::end(Keyboard.Keys))
                {
                    auto Empty = std::find(
                        std::begin(Keyboard.Keys), std::end(Keyboard.Keys), 0);
                    if (Empty == std::end(Keyboard.Keys)) return false;
                    *Empty = Usage;
                }
                else if (!Down && Found != std::end(Keyboard.Keys)) *Found = 0;
            }
            return Submit(&Keyboard, sizeof(Keyboard));
        }

        bool SendPointer(int X, int Y)
        {
            Mouse.X = static_cast<USHORT>(std::clamp(X, 0, 65535));
            Mouse.Y = static_cast<USHORT>(std::clamp(Y, 0, 65535));
            return SubmitMouse();
        }

        bool SendButton(int Button, bool Down)
        {
            if (Button < 1 || Button > 5) return false;
            const UCHAR Bit = static_cast<UCHAR>(1u << (Button - 1));
            if (Down) Mouse.Buttons |= Bit;
            else Mouse.Buttons &= ~Bit;
            return SubmitMouse();
        }

        bool SendWheel(int Delta, bool Horizontal)
        {
            const int Ticks = std::clamp(Delta / WHEEL_DELTA, -127, 127);
            if (Horizontal) Mouse.HorizontalWheel = static_cast<CHAR>(Ticks);
            else Mouse.Wheel = static_cast<CHAR>(Ticks);
            const bool Result = SubmitMouse();
            Mouse.Wheel = 0;
            Mouse.HorizontalWheel = 0;
            return Result;
        }

    private:
        bool SubmitMouse()
        {
            return Submit(&Mouse, sizeof(Mouse));
        }

        bool Submit(void* Report, DWORD Size)
        {
            if (!Available()) return false;
            DWORD Returned = 0;
            if (DeviceIoControl(
                    Device, IOCTL_VMMANAGER_VHF_SUBMIT_REPORT,
                    Report, Size, nullptr, 0, &Returned, nullptr)) return true;
            CloseHandle(Device);
            Device = INVALID_HANDLE_VALUE;
            return false;
        }

        HANDLE Device = INVALID_HANDLE_VALUE;
        VMMANAGER_KEYBOARD_REPORT Keyboard = {
            VMMANAGER_KEYBOARD_REPORT_ID, 0, 0, {0}};
        VMMANAGER_MOUSE_REPORT Mouse = {
            VMMANAGER_MOUSE_REPORT_ID, 0, 0, 0, 0, 0};
    };

    VhfInput Vhf;

    bool PreferVhfInput()
    {
        // Keep the experimental kernel HID path opt-in until its reports have
        // been validated end-to-end. SendInput is the proven normal-desktop
        // backend and must remain the reliable default.
        char Value[8] = {};
        const DWORD Length = GetEnvironmentVariableA(
            "VMMANAGER_VHF_INPUT",
            Value,
            static_cast<DWORD>(std::size(Value)));
        return Length == 1 && Value[0] == '1';
    }

    DisplayGeometry IddGeometry()
    {
        DisplayGeometry Geometry = {};
        Geometry.VirtualLeft = GetSystemMetrics(SM_XVIRTUALSCREEN);
        Geometry.VirtualTop = GetSystemMetrics(SM_YVIRTUALSCREEN);
        Geometry.VirtualWidth = GetSystemMetrics(SM_CXVIRTUALSCREEN);
        Geometry.VirtualHeight = GetSystemMetrics(SM_CYVIRTUALSCREEN);

        for (DWORD Index = 0;; ++Index)
        {
            DISPLAY_DEVICEW Device = {};
            Device.cb = sizeof(Device);
            if (!EnumDisplayDevicesW(nullptr, Index, &Device, 0))
            {
                break;
            }
            if (wcsstr(Device.DeviceString, L"IddSampleDriver") == nullptr &&
                wcsstr(Device.DeviceString, L"VMManager") == nullptr)
            {
                continue;
            }

            DEVMODEW Mode = {};
            Mode.dmSize = sizeof(Mode);
            if (EnumDisplaySettingsExW(
                    Device.DeviceName, ENUM_CURRENT_SETTINGS, &Mode, 0))
            {
                Geometry.Left = Mode.dmPosition.x;
                Geometry.Top = Mode.dmPosition.y;
                Geometry.Width = static_cast<LONG>(Mode.dmPelsWidth);
                Geometry.Height = static_cast<LONG>(Mode.dmPelsHeight);
                break;
            }
        }
        return Geometry;
    }

    bool ReadExact(HANDLE Port, void* Destination, DWORD Length)
    {
        auto* Current = static_cast<BYTE*>(Destination);
        DWORD Remaining = Length;
        while (Remaining != 0)
        {
            DWORD Read = 0;
            if (!ReadFile(Port, Current, Remaining, &Read, nullptr) || Read == 0)
            {
                return false;
            }
            Current += Read;
            Remaining -= Read;
        }
        return true;
    }

    struct WatchdogContext
    {
        HANDLE Port = INVALID_HANDLE_VALUE;
        volatile LONG Stop = 0;
        volatile LONG TimedOut = 0;
        volatile LONG64 LastHostActivity = 0;
    };

    DWORD WINAPI WatchdogThread(void* Parameter)
    {
        auto* Context = static_cast<WatchdogContext*>(Parameter);
        while (InterlockedCompareExchange(&Context->Stop, 0, 0) == 0)
        {
            Sleep(250);
            const auto Last = static_cast<ULONGLONG>(
                InterlockedCompareExchange64(
                    &Context->LastHostActivity, 0, 0));
            if (Last != 0 && GetTickCount64() - Last > 3500)
            {
                InterlockedExchange(&Context->TimedOut, 1);
                CancelIoEx(Context->Port, nullptr);
                return ERROR_TIMEOUT;
            }
        }
        return ERROR_SUCCESS;
    }

    void SendKey(uint16_t ScanCode, bool Down)
    {
        if (PreferVhfInput() && Vhf.SendKey(ScanCode, Down)) return;
        INPUT Event = {};
        Event.type = INPUT_KEYBOARD;
        Event.ki.wScan = ScanCode & 0xff;
        Event.ki.dwFlags = KEYEVENTF_SCANCODE;
        if ((ScanCode & 0x100) != 0)
        {
            Event.ki.dwFlags |= KEYEVENTF_EXTENDEDKEY;
        }
        if (!Down)
        {
            Event.ki.dwFlags |= KEYEVENTF_KEYUP;
        }
        SendInput(1, &Event, sizeof(Event));
    }

    DWORD ButtonFlag(int Button, bool Down)
    {
        switch (Button)
        {
        case 1: return Down ? MOUSEEVENTF_LEFTDOWN : MOUSEEVENTF_LEFTUP;
        case 2: return Down ? MOUSEEVENTF_MIDDLEDOWN : MOUSEEVENTF_MIDDLEUP;
        case 3: return Down ? MOUSEEVENTF_RIGHTDOWN : MOUSEEVENTF_RIGHTUP;
        case 4:
        case 5: return Down ? MOUSEEVENTF_XDOWN : MOUSEEVENTF_XUP;
        default: return 0;
        }
    }

    void SendButton(int Button, bool Down)
    {
        if (PreferVhfInput() && Vhf.SendButton(Button, Down)) return;
        const DWORD Flag = ButtonFlag(Button, Down);
        if (Flag == 0)
        {
            return;
        }
        INPUT Event = {};
        Event.type = INPUT_MOUSE;
        Event.mi.dwFlags = Flag;
        if (Button == 4 || Button == 5)
        {
            Event.mi.mouseData = Button == 4 ? XBUTTON1 : XBUTTON2;
        }
        SendInput(1, &Event, sizeof(Event));
    }

    void SendPointer(const DisplayGeometry& Geometry, int X, int Y)
    {
        if (PreferVhfInput() && Vhf.SendPointer(X, Y)) return;
        if (!Geometry.Valid())
        {
            return;
        }
        X = std::clamp(X, 0, 65535);
        Y = std::clamp(Y, 0, 65535);
        const LONG PixelX = Geometry.Left +
            MulDiv(X, std::max(Geometry.Width - 1, 1L), 65535);
        const LONG PixelY = Geometry.Top +
            MulDiv(Y, std::max(Geometry.Height - 1, 1L), 65535);

        INPUT Event = {};
        Event.type = INPUT_MOUSE;
        Event.mi.dx = MulDiv(
            PixelX - Geometry.VirtualLeft,
            65535,
            Geometry.VirtualWidth - 1);
        Event.mi.dy = MulDiv(
            PixelY - Geometry.VirtualTop,
            65535,
            Geometry.VirtualHeight - 1);
        Event.mi.dwFlags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK;
        SendInput(1, &Event, sizeof(Event));
    }

    void SendWheel(int Delta, bool Horizontal)
    {
        if (PreferVhfInput() && Vhf.SendWheel(Delta, Horizontal)) return;
        INPUT Event = {};
        Event.type = INPUT_MOUSE;
        Event.mi.mouseData = static_cast<DWORD>(Delta);
        Event.mi.dwFlags = Horizontal ? MOUSEEVENTF_HWHEEL : MOUSEEVENTF_WHEEL;
        SendInput(1, &Event, sizeof(Event));
    }

    struct DesktopDisplay
    {
        std::wstring Name;
        DEVMODEW Mode = {};
        bool IsIdd = false;
        bool IsPrimary = false;
    };

    struct DisplayTopologySnapshot
    {
        std::vector<DISPLAYCONFIG_PATH_INFO> Paths;
        std::vector<DISPLAYCONFIG_MODE_INFO> Modes;
        bool Valid = false;
    };

    DisplayTopologySnapshot RecoveryTopology;

    void MoveVisibleWindowsTo(const RECT& Target)
    {
        EnumWindows(
            [](HWND Window, LPARAM Parameter) -> BOOL
            {
                const auto& TargetRect = *reinterpret_cast<const RECT*>(Parameter);
                if (!IsWindowVisible(Window) || GetWindow(Window, GW_OWNER) != nullptr)
                {
                    return TRUE;
                }
                const LONG_PTR ExStyle = GetWindowLongPtrW(Window, GWL_EXSTYLE);
                if ((ExStyle & WS_EX_TOOLWINDOW) != 0)
                {
                    return TRUE;
                }
                RECT WindowRect = {};
                RECT Intersection = {};
                if (!GetWindowRect(Window, &WindowRect) ||
                    IntersectRect(&Intersection, &WindowRect, &TargetRect))
                {
                    return TRUE;
                }
                const LONG WindowWidth = WindowRect.right - WindowRect.left;
                const LONG WindowHeight = WindowRect.bottom - WindowRect.top;
                const LONG X = TargetRect.left + std::max(
                    0L,
                    ((TargetRect.right - TargetRect.left) - WindowWidth) / 2);
                const LONG Y = TargetRect.top + std::max(
                    0L,
                    ((TargetRect.bottom - TargetRect.top) - WindowHeight) / 2);
                SetWindowPos(
                    Window,
                    nullptr,
                    X,
                    Y,
                    0,
                    0,
                    SWP_ASYNCWINDOWPOS | SWP_NOACTIVATE | SWP_NOZORDER | SWP_NOSIZE);
                return TRUE;
            },
            reinterpret_cast<LPARAM>(&Target));
    }

    LONG MakeDisplayPrimary(
        const std::wstring& DeviceName, bool CaptureRecovery = true)
    {
        UINT32 PathCount = 0;
        UINT32 ModeCount = 0;
        LONG Result = GetDisplayConfigBufferSizes(
            QDC_ONLY_ACTIVE_PATHS, &PathCount, &ModeCount);
        if (Result != ERROR_SUCCESS)
        {
            return Result;
        }

        std::vector<DISPLAYCONFIG_PATH_INFO> Paths(PathCount);
        std::vector<DISPLAYCONFIG_MODE_INFO> Modes(ModeCount);
        Result = QueryDisplayConfig(
            QDC_ONLY_ACTIVE_PATHS,
            &PathCount,
            Paths.data(),
            &ModeCount,
            Modes.data(),
            nullptr);
        if (Result != ERROR_SUCCESS)
        {
            return Result;
        }
        Paths.resize(PathCount);
        Modes.resize(ModeCount);
        if (CaptureRecovery && !RecoveryTopology.Valid)
        {
            RecoveryTopology.Paths = Paths;
            RecoveryTopology.Modes = Modes;
            RecoveryTopology.Valid = true;
        }

        UINT32 IddSourceMode = DISPLAYCONFIG_PATH_MODE_IDX_INVALID;
        for (const auto& Path : Paths)
        {
            DISPLAYCONFIG_SOURCE_DEVICE_NAME Source = {};
            Source.header.type = DISPLAYCONFIG_DEVICE_INFO_GET_SOURCE_NAME;
            Source.header.size = sizeof(Source);
            Source.header.adapterId = Path.sourceInfo.adapterId;
            Source.header.id = Path.sourceInfo.id;
            if (DisplayConfigGetDeviceInfo(&Source.header) != ERROR_SUCCESS ||
                DeviceName != Source.viewGdiDeviceName)
            {
                continue;
            }
            IddSourceMode = Path.sourceInfo.modeInfoIdx;
            break;
        }
        if (IddSourceMode == DISPLAYCONFIG_PATH_MODE_IDX_INVALID ||
            IddSourceMode >= Modes.size() ||
            Modes[IddSourceMode].infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE)
        {
            return ERROR_NOT_FOUND;
        }

        const POINTL Origin = Modes[IddSourceMode].sourceMode.position;
        if (Origin.x == 0 && Origin.y == 0)
        {
            return ERROR_SUCCESS;
        }
        for (auto& Mode : Modes)
        {
            if (Mode.infoType != DISPLAYCONFIG_MODE_INFO_TYPE_SOURCE)
            {
                continue;
            }
            Mode.sourceMode.position.x -= Origin.x;
            Mode.sourceMode.position.y -= Origin.y;
        }

        return SetDisplayConfig(
            PathCount,
            Paths.data(),
            ModeCount,
            Modes.data(),
            SDC_APPLY |
                SDC_USE_SUPPLIED_DISPLAY_CONFIG |
                SDC_ALLOW_CHANGES);
    }

    void MoveWindowsToPrimary()
    {
        for (DWORD Index = 0;; ++Index)
        {
            DISPLAY_DEVICEW Device = {};
            Device.cb = sizeof(Device);
            if (!EnumDisplayDevicesW(nullptr, Index, &Device, 0)) break;
            if ((Device.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE) == 0) continue;
            DEVMODEW Mode = {};
            Mode.dmSize = sizeof(Mode);
            if (!EnumDisplaySettingsExW(
                    Device.DeviceName, ENUM_CURRENT_SETTINGS, &Mode, 0)) return;
            const RECT Rect = {
                Mode.dmPosition.x,
                Mode.dmPosition.y,
                Mode.dmPosition.x + static_cast<LONG>(Mode.dmPelsWidth),
                Mode.dmPosition.y + static_cast<LONG>(Mode.dmPelsHeight)};
            MoveVisibleWindowsTo(Rect);
            return;
        }
    }

    void RestoreRecoveryTopology()
    {
        if (!RecoveryTopology.Valid) return;
        const LONG Result = SetDisplayConfig(
            static_cast<UINT32>(RecoveryTopology.Paths.size()),
            RecoveryTopology.Paths.data(),
            static_cast<UINT32>(RecoveryTopology.Modes.size()),
            RecoveryTopology.Modes.data(),
            SDC_APPLY | SDC_USE_SUPPLIED_DISPLAY_CONFIG | SDC_ALLOW_CHANGES);
        RecoveryTopology.Valid = false;
        RecoveryTopology.Paths.clear();
        RecoveryTopology.Modes.clear();
        if (Result == ERROR_SUCCESS)
        {
            Sleep(250);
            MoveWindowsToPrimary();
        }
        WriteModeStatus(0, 0, 0, 0, Result);
    }

    void PreferRecoveryDisplayAtStartup()
    {
        std::wstring Recovery;
        bool IddIsPrimary = false;
        for (DWORD Index = 0;; ++Index)
        {
            DISPLAY_DEVICEW Device = {};
            Device.cb = sizeof(Device);
            if (!EnumDisplayDevicesW(nullptr, Index, &Device, 0)) break;
            if ((Device.StateFlags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP) == 0) continue;
            const bool IsIdd =
                wcsstr(Device.DeviceString, L"IddSampleDriver") != nullptr ||
                wcsstr(Device.DeviceString, L"VMManager") != nullptr;
            if (IsIdd && (Device.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE) != 0)
                IddIsPrimary = true;
            else if (!IsIdd && Recovery.empty()) Recovery = Device.DeviceName;
        }
        if (IddIsPrimary && !Recovery.empty())
        {
            MakeDisplayPrimary(Recovery, false);
            Sleep(250);
            MoveWindowsToPrimary();
        }
    }

    void RequestMode(int Width, int Height, int RefreshMilliHz, bool MakePrimary)
    {
        if (Width <= 0 || Height <= 0 || RefreshMilliHz <= 0)
        {
            return;
        }

        std::vector<DesktopDisplay> Displays;
        size_t IddIndex = SIZE_MAX;
        for (DWORD DeviceIndex = 0;; ++DeviceIndex)
        {
            DISPLAY_DEVICEW Device = {};
            Device.cb = sizeof(Device);
            if (!EnumDisplayDevicesW(nullptr, DeviceIndex, &Device, 0))
            {
                break;
            }
            if ((Device.StateFlags & DISPLAY_DEVICE_ATTACHED_TO_DESKTOP) == 0)
            {
                continue;
            }
            DesktopDisplay Display = {};
            Display.Name = Device.DeviceName;
            Display.Mode.dmSize = sizeof(Display.Mode);
            Display.IsIdd =
                wcsstr(Device.DeviceString, L"IddSampleDriver") != nullptr ||
                wcsstr(Device.DeviceString, L"VMManager") != nullptr;
            Display.IsPrimary =
                (Device.StateFlags & DISPLAY_DEVICE_PRIMARY_DEVICE) != 0;
            if (!EnumDisplaySettingsExW(
                    Device.DeviceName,
                    ENUM_CURRENT_SETTINGS,
                    &Display.Mode,
                    0))
            {
                continue;
            }
            Displays.push_back(Display);
            if (Display.IsIdd)
            {
                IddIndex = Displays.size() - 1;
            }
        }
        if (IddIndex == SIZE_MAX)
        {
            return;
        }

        auto& Idd = Displays[IddIndex];

        DEVMODEW Best = {};
        int BestDifference = INT_MAX;
        for (DWORD ModeIndex = 0;; ++ModeIndex)
        {
            DEVMODEW Candidate = {};
            Candidate.dmSize = sizeof(Candidate);
            if (!EnumDisplaySettingsExW(
                    Idd.Name.c_str(), ModeIndex, &Candidate, 0))
            {
                break;
            }
            if (Candidate.dmPelsWidth != static_cast<DWORD>(Width) ||
                Candidate.dmPelsHeight != static_cast<DWORD>(Height))
            {
                continue;
            }
            const int Difference = std::abs(
                static_cast<int>(Candidate.dmDisplayFrequency) * 1000 -
                RefreshMilliHz);
            if (Difference < BestDifference)
            {
                Best = Candidate;
                BestDifference = Difference;
            }
        }
        if (BestDifference == INT_MAX)
        {
            return;
        }

        Best.dmPosition = Idd.Mode.dmPosition;
        Best.dmFields |=
            DM_POSITION | DM_PELSWIDTH | DM_PELSHEIGHT | DM_DISPLAYFREQUENCY;
        const LONG ModeResult = ChangeDisplaySettingsExW(
            Idd.Name.c_str(), &Best, nullptr, 0, nullptr);
        LONG TopologyResult = ERROR_SUCCESS;
        if (ModeResult == DISP_CHANGE_SUCCESSFUL && MakePrimary)
        {
            TopologyResult = MakeDisplayPrimary(Idd.Name);
            if (TopologyResult == ERROR_SUCCESS)
            {
                const RECT IddRect = {
                    0,
                    0,
                    static_cast<LONG>(Best.dmPelsWidth),
                    static_cast<LONG>(Best.dmPelsHeight)};
                Sleep(250);
                MoveVisibleWindowsTo(IddRect);
            }
        }
        WriteModeStatus(
            Best.dmPelsWidth,
            Best.dmPelsHeight,
            Best.dmDisplayFrequency,
            ModeResult,
            TopologyResult);
    }
}

int WINAPI wWinMain(HINSTANCE, HINSTANCE, PWSTR, int)
{
    SetProcessDpiAwarenessContext(DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2);
    PreferRecoveryDisplayAtStartup();
    for (;;)
    {
        HANDLE Port = OpenControlPort();
        if (Port == INVALID_HANDLE_VALUE)
        {
            WriteStatus("control-port-open-failed", GetLastError());
            Sleep(1000);
            continue;
        }

        WriteStatus("waiting-for-host");
        DisplayGeometry Geometry = IddGeometry();
        ULONGLONG GeometryRead = GetTickCount64();
        std::vector<uint16_t> HeldKeys;
        std::vector<int> HeldButtons;
        bool ReceivedMessage = false;
        WatchdogContext Watchdog = {};
        Watchdog.Port = Port;
        HANDLE WatchdogHandle = CreateThread(
            nullptr, 0, WatchdogThread, &Watchdog, 0, nullptr);

        InputMessage Message = {};
        while (ReadExact(Port, &Message, sizeof(Message)))
        {
            if (memcmp(Message.Magic, kMagic, sizeof(kMagic)) != 0 ||
                Message.Version != kVersion)
            {
                continue;
            }
            if (!ReceivedMessage)
            {
                WriteStatus(
                    PreferVhfInput() && Vhf.Available()
                        ? "connected-vhf"
                        : "connected-sendinput");
                ReceivedMessage = true;
            }
            InterlockedExchange64(
                &Watchdog.LastHostActivity,
                static_cast<LONG64>(GetTickCount64()));
            if (GetTickCount64() - GeometryRead > 2000)
            {
                Geometry = IddGeometry();
                GeometryRead = GetTickCount64();
            }

            switch (Message.Type)
            {
            case MessageType::Key:
            {
                const auto Code = static_cast<uint16_t>(Message.A);
                const bool Down = Message.B != 0;
                SendKey(Code, Down);
                if (Down && std::find(HeldKeys.begin(), HeldKeys.end(), Code) == HeldKeys.end())
                {
                    HeldKeys.push_back(Code);
                }
                else if (!Down)
                {
                    HeldKeys.erase(std::remove(HeldKeys.begin(), HeldKeys.end(), Code), HeldKeys.end());
                }
                break;
            }
            case MessageType::Pointer:
                SendPointer(Geometry, Message.A, Message.B);
                break;
            case MessageType::Button:
                SendButton(Message.A, Message.B != 0);
                if (Message.B != 0 &&
                    std::find(HeldButtons.begin(), HeldButtons.end(), Message.A) == HeldButtons.end())
                {
                    HeldButtons.push_back(Message.A);
                }
                else if (Message.B == 0)
                {
                    HeldButtons.erase(
                        std::remove(HeldButtons.begin(), HeldButtons.end(), Message.A),
                        HeldButtons.end());
                }
                break;
            case MessageType::Wheel:
                SendWheel(Message.A, Message.B != 0);
                break;
            case MessageType::ReleaseAll:
                for (auto Code : HeldKeys) SendKey(Code, false);
                for (auto Button : HeldButtons) SendButton(Button, false);
                HeldKeys.clear();
                HeldButtons.clear();
                break;
            case MessageType::Ping:
                Geometry = IddGeometry();
                GeometryRead = GetTickCount64();
                break;
            case MessageType::Mode:
                RequestMode(Message.A, Message.B, Message.C, Message.D != 0);
                Geometry = IddGeometry();
                GeometryRead = GetTickCount64();
                break;
            }
        }

        const DWORD ReadError = GetLastError();
        const DWORD Error = InterlockedCompareExchange(
            &Watchdog.TimedOut, 0, 0) != 0 ? WAIT_TIMEOUT : (
                ReceivedMessage || ReadError == ERROR_NO_SYSTEM_RESOURCES
                    ? ERROR_SUCCESS : ReadError);
        InterlockedExchange(&Watchdog.Stop, 1);
        if (WatchdogHandle != nullptr)
        {
            WaitForSingleObject(WatchdogHandle, 1000);
            CloseHandle(WatchdogHandle);
        }
        for (auto Code : HeldKeys) SendKey(Code, false);
        for (auto Button : HeldButtons) SendButton(Button, false);
        CloseHandle(Port);
        RestoreRecoveryTopology();
        WriteStatus("waiting-for-host", Error);
        Sleep(500);
    }
}
