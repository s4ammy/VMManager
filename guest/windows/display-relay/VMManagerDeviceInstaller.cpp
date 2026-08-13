/* Minimal redistributable root-device installer; DevCon itself is WDK-only. */
#define WIN32_LEAN_AND_MEAN
#include <windows.h>
#include <devguid.h>
#include <newdev.h>
#include <setupapi.h>

#include <cstdio>
#include <cwchar>
#include <string>
#include <vector>

#pragma comment(lib, "Newdev.lib")
#pragma comment(lib, "Setupapi.lib")

namespace
{
    constexpr wchar_t kHardwareId[] = L"Root\\VMManagerVHF";

    bool IsOurDevice(HDEVINFO Devices, SP_DEVINFO_DATA& Device)
    {
        DWORD Type = 0;
        DWORD Needed = 0;
        SetupDiGetDeviceRegistryPropertyW(
            Devices, &Device, SPDRP_HARDWAREID, &Type, nullptr, 0, &Needed);
        if (Needed == 0 || Type != REG_MULTI_SZ) return false;
        std::vector<BYTE> Buffer(Needed);
        if (!SetupDiGetDeviceRegistryPropertyW(
                Devices, &Device, SPDRP_HARDWAREID, &Type,
                Buffer.data(), Needed, nullptr)) return false;
        const wchar_t* Current = reinterpret_cast<const wchar_t*>(Buffer.data());
        while (*Current != L'\0')
        {
            if (_wcsicmp(Current, kHardwareId) == 0) return true;
            Current += wcslen(Current) + 1;
        }
        return false;
    }

    bool FindDevice(HDEVINFO Devices, SP_DEVINFO_DATA& Match)
    {
        for (DWORD Index = 0;; ++Index)
        {
            SP_DEVINFO_DATA Device = {};
            Device.cbSize = sizeof(Device);
            if (!SetupDiEnumDeviceInfo(Devices, Index, &Device)) break;
            if (IsOurDevice(Devices, Device))
            {
                Match = Device;
                return true;
            }
        }
        return false;
    }

    DWORD Create(const wchar_t* InfPath)
    {
        wchar_t FullInf[MAX_PATH] = {};
        if (GetFullPathNameW(InfPath, ARRAYSIZE(FullInf), FullInf, nullptr) == 0)
            return GetLastError();

        HDEVINFO Devices = SetupDiCreateDeviceInfoList(&GUID_DEVCLASS_SYSTEM, nullptr);
        if (Devices == INVALID_HANDLE_VALUE) return GetLastError();
        SP_DEVINFO_DATA Device = {};
        Device.cbSize = sizeof(Device);
        if (!FindDevice(Devices, Device))
        {
            if (!SetupDiCreateDeviceInfoW(
                    Devices, L"VMManager Virtual HID", &GUID_DEVCLASS_SYSTEM,
                    nullptr, nullptr, DICD_GENERATE_ID, &Device))
            {
                const DWORD Error = GetLastError();
                SetupDiDestroyDeviceInfoList(Devices);
                return Error;
            }
            // An explicit NUL plus the literal terminator makes a MULTI_SZ.
            constexpr wchar_t Ids[] = L"Root\\VMManagerVHF\0";
            if (!SetupDiSetDeviceRegistryPropertyW(
                    Devices, &Device, SPDRP_HARDWAREID,
                    reinterpret_cast<const BYTE*>(Ids), sizeof(Ids)) ||
                !SetupDiCallClassInstaller(DIF_REGISTERDEVICE, Devices, &Device))
            {
                const DWORD Error = GetLastError();
                SetupDiDestroyDeviceInfoList(Devices);
                return Error;
            }
        }
        SetupDiDestroyDeviceInfoList(Devices);

        BOOL Reboot = FALSE;
        if (!UpdateDriverForPlugAndPlayDevicesW(
                nullptr, kHardwareId, FullInf, INSTALLFLAG_FORCE, &Reboot))
            return GetLastError();
        wprintf(L"installed%s\n", Reboot ? L"; reboot required" : L"");
        return ERROR_SUCCESS;
    }

    DWORD Remove()
    {
        HDEVINFO Devices = SetupDiGetClassDevsW(
            nullptr, nullptr, nullptr, DIGCF_ALLCLASSES);
        if (Devices == INVALID_HANDLE_VALUE) return GetLastError();
        DWORD Result = ERROR_NOT_FOUND;
        for (DWORD Index = 0;; ++Index)
        {
            SP_DEVINFO_DATA Device = {};
            Device.cbSize = sizeof(Device);
            if (!SetupDiEnumDeviceInfo(Devices, Index, &Device)) break;
            if (!IsOurDevice(Devices, Device)) continue;
            SP_REMOVEDEVICE_PARAMS Params = {};
            Params.ClassInstallHeader.cbSize = sizeof(SP_CLASSINSTALL_HEADER);
            Params.ClassInstallHeader.InstallFunction = DIF_REMOVE;
            Params.Scope = DI_REMOVEDEVICE_GLOBAL;
            if (SetupDiSetClassInstallParamsW(
                    Devices, &Device, &Params.ClassInstallHeader, sizeof(Params)) &&
                SetupDiCallClassInstaller(DIF_REMOVE, Devices, &Device))
                Result = ERROR_SUCCESS;
            else
                Result = GetLastError();
        }
        SetupDiDestroyDeviceInfoList(Devices);
        return Result == ERROR_NOT_FOUND ? ERROR_SUCCESS : Result;
    }
}

int wmain(int argc, wchar_t** argv)
{
    DWORD Result = ERROR_INVALID_PARAMETER;
    if (argc == 3 && _wcsicmp(argv[1], L"install") == 0)
        Result = Create(argv[2]);
    else if (argc == 2 && _wcsicmp(argv[1], L"remove") == 0)
        Result = Remove();
    else
        fwprintf(stderr, L"usage: %ls install <inf> | remove\n", argv[0]);
    if (Result != ERROR_SUCCESS)
        fwprintf(stderr, L"device operation failed: %lu\n", Result);
    return static_cast<int>(Result);
}
