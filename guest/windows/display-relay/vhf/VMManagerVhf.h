#pragma once

#include <initguid.h>

// {4C778D9F-2D8F-4C2C-87C8-6D9295BF355E}
DEFINE_GUID(
    GUID_DEVINTERFACE_VMMANAGER_VHF,
    0x4c778d9f, 0x2d8f, 0x4c2c,
    0x87, 0xc8, 0x6d, 0x92, 0x95, 0xbf, 0x35, 0x5e);

#define IOCTL_VMMANAGER_VHF_SUBMIT_REPORT \
    CTL_CODE(FILE_DEVICE_UNKNOWN, 0x900, METHOD_BUFFERED, FILE_WRITE_DATA)

#define VMMANAGER_KEYBOARD_REPORT_ID 1
#define VMMANAGER_MOUSE_REPORT_ID 2

#pragma pack(push, 1)
typedef struct _VMMANAGER_KEYBOARD_REPORT
{
    UCHAR ReportId;
    UCHAR Modifiers;
    UCHAR Reserved;
    UCHAR Keys[6];
} VMMANAGER_KEYBOARD_REPORT;

typedef struct _VMMANAGER_MOUSE_REPORT
{
    UCHAR ReportId;
    UCHAR Buttons;
    USHORT X;
    USHORT Y;
    CHAR Wheel;
    CHAR HorizontalWheel;
} VMMANAGER_MOUSE_REPORT;
#pragma pack(pop)
