#!/usr/bin/env python3
"""Build & 4 KiB-sign YupeiAudio.driver (macOS CoreAudio AudioServerPlugIn for
Xiaomi Pad 8 Built-in Speakers + native Volume HUD) on macos-26 runner."""
import argparse
import hashlib
import json
from pathlib import Path
import plistlib
import re
import shutil
import struct
import subprocess

NAME = 'YupeiAudio'
BUNDLE_ID = 'org.yupei.audio.YupeiAudio'
BUNDLE_REL = f'Library/Audio/Plug-Ins/HAL/{NAME}.driver'
FACTORY_UUID = 'A3E5B9C1-4D28-4F6E-9B12-7E8C3A45F019'
PLUGIN_TYPE_UUID = '443ABAB8-E7B3-491A-B985-BEB9187030DB'  # kAudioServerPlugInTypeUUID

YUPEI_AUDIO_C = r'''
// SPDX-License-Identifier: BSD-2-Clause-Patent
// Minimal, standards-compliant CoreAudio AudioServerPlugIn for Xiaomi Pad 8 (yupei)
// Publishes a Built-in Speakers output device (48 kHz 2ch Float32) with hardware
// master Volume + Mute controls so macOS Volume HUD & System Settings Sound work.
#include <CoreAudio/AudioServerPlugIn.h>
#include <CoreFoundation/CoreFoundation.h>
#include <dispatch/dispatch.h>
#include <mach/mach_time.h>
#include <pthread.h>
#include <math.h>
#include <stdint.h>
#include <string.h>

enum {
    kObjectID_PlugIn        = kAudioObjectPlugInObject,
    kObjectID_Device        = 2,
    kObjectID_Stream_Output = 3,
    kObjectID_Volume_Master = 4,
    kObjectID_Mute_Master   = 5,
};

#define kSampleRate           48000.0
#define kChannels             2
#define kBytesPerFrame        (sizeof(Float32) * kChannels)
#define kRingBufferFrames     4800
#define kMinVolumeDb          (-60.0f)
#define kMaxVolumeDb          (0.0f)

static AudioServerPlugInHostRef gHost = NULL;
static pthread_mutex_t gLock = PTHREAD_MUTEX_INITIALIZER;
static UInt32 gRefCount = 1;
static UInt32 gIOClients = 0;
static UInt64 gIOStartHost = 0;
static UInt64 gIOSeed = 1;
static Float64 gHostTicksPerFrame = 0.0;
static Float32 gVolumeScalar = 0.75f;
static UInt32 gMute = 0;

static Float32 scalarToDb(Float32 s) {
    if (s <= 0.0f) return kMinVolumeDb;
    if (s >= 1.0f) return kMaxVolumeDb;
    return kMinVolumeDb + s * (kMaxVolumeDb - kMinVolumeDb);
}

static Float32 dbToScalar(Float32 db) {
    if (db <= kMinVolumeDb) return 0.0f;
    if (db >= kMaxVolumeDb) return 1.0f;
    return (db - kMinVolumeDb) / (kMaxVolumeDb - kMinVolumeDb);
}

static void fillStreamDesc(AudioStreamBasicDescription *d) {
    memset(d, 0, sizeof(*d));
    d->mSampleRate       = kSampleRate;
    d->mFormatID         = kAudioFormatLinearPCM;
    d->mFormatFlags      = kAudioFormatFlagIsFloat | kAudioFormatFlagsNativeEndian | kAudioFormatFlagIsPacked;
    d->mBytesPerPacket   = kBytesPerFrame;
    d->mFramesPerPacket  = 1;
    d->mBytesPerFrame    = kBytesPerFrame;
    d->mChannelsPerFrame = kChannels;
    d->mBitsPerChannel   = 32;
}

static void notifyChanged(AudioObjectID obj, AudioObjectPropertySelector sel, AudioObjectPropertyScope scope) {
    if (!gHost) return;
    AudioObjectPropertyAddress addr = { sel, scope, kAudioObjectPropertyElementMain };
    dispatch_async(dispatch_get_global_queue(QOS_CLASS_DEFAULT, 0), ^{
        if (gHost) gHost->PropertiesChanged(gHost, obj, 1, &addr);
    });
}

static HRESULT Yupei_QueryInterface(void *inDriver, REFIID inUUID, LPVOID *outInterface) {
    if (!outInterface) return kAudioHardwareIllegalOperationError;
    CFUUIDRef req = CFUUIDCreateFromUUIDBytes(NULL, inUUID);
    Boolean match = CFEqual(req, IUnknownUUID) || CFEqual(req, kAudioServerPlugInDriverInterfaceUUID);
    CFRelease(req);
    if (match) {
        __sync_fetch_and_add(&gRefCount, 1);
        *outInterface = inDriver;
        return S_OK;
    }
    *outInterface = NULL;
    return E_NOINTERFACE;
}

static ULONG Yupei_AddRef(void *inDriver) {
    (void)inDriver;
    return __sync_add_and_fetch(&gRefCount, 1);
}

static ULONG Yupei_Release(void *inDriver) {
    (void)inDriver;
    return __sync_sub_and_fetch(&gRefCount, 1);
}

static OSStatus Yupei_Initialize(AudioServerPlugInDriverRef inDriver, AudioServerPlugInHostRef inHost) {
    (void)inDriver;
    gHost = inHost;
    mach_timebase_info_data_t tb = {0, 0};
    mach_timebase_info(&tb);
    Float64 ticksPerSec = (tb.numer && tb.denom) ? (1e9 * (Float64)tb.denom / (Float64)tb.numer) : 19200000.0;
    gHostTicksPerFrame = ticksPerSec / kSampleRate;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_CreateDevice(AudioServerPlugInDriverRef d, CFDictionaryRef desc,
                                   const AudioServerPlugInClientInfo *ci, AudioObjectID *out) {
    (void)d; (void)desc; (void)ci; (void)out;
    return kAudioHardwareUnsupportedOperationError;
}

static OSStatus Yupei_DestroyDevice(AudioServerPlugInDriverRef d, AudioObjectID dev) {
    (void)d; (void)dev;
    return kAudioHardwareUnsupportedOperationError;
}

static OSStatus Yupei_AddDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID dev, const AudioServerPlugInClientInfo *ci) {
    (void)d; (void)dev; (void)ci;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_RemoveDeviceClient(AudioServerPlugInDriverRef d, AudioObjectID dev, const AudioServerPlugInClientInfo *ci) {
    (void)d; (void)dev; (void)ci;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_PerformDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt64 action, void *info) {
    (void)d; (void)dev; (void)action; (void)info;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_AbortDeviceConfigurationChange(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt64 action, void *info) {
    (void)d; (void)dev; (void)action; (void)info;
    return kAudioHardwareNoError;
}

static Boolean Yupei_HasProperty(AudioServerPlugInDriverRef d, AudioObjectID obj, pid_t pid,
                                 const AudioObjectPropertyAddress *addr) {
    (void)d; (void)pid;
    if (!addr) return false;
    AudioObjectPropertySelector s = addr->mSelector;
    switch (obj) {
        case kObjectID_PlugIn:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioObjectPropertyManufacturer:
                case kAudioObjectPropertyOwnedObjects:
                case kAudioPlugInPropertyDeviceList:
                case kAudioPlugInPropertyTranslateUIDToDevice:
                case kAudioPlugInPropertyResourceBundle:
                    return true;
                default: return false;
            }
        case kObjectID_Device:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioObjectPropertyName:
                case kAudioObjectPropertyManufacturer:
                case kAudioObjectPropertyOwnedObjects:
                case kAudioObjectPropertyControlList:
                case kAudioDevicePropertyDeviceUID:
                case kAudioDevicePropertyModelUID:
                case kAudioDevicePropertyTransportType:
                case kAudioDevicePropertyRelatedDevices:
                case kAudioDevicePropertyClockDomain:
                case kAudioDevicePropertyDeviceIsAlive:
                case kAudioDevicePropertyDeviceIsRunning:
                case kAudioDevicePropertyDeviceCanBeDefaultDevice:
                case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
                case kAudioDevicePropertyLatency:
                case kAudioDevicePropertyStreams:
                case kAudioDevicePropertySafetyOffset:
                case kAudioDevicePropertyNominalSampleRate:
                case kAudioDevicePropertyAvailableNominalSampleRates:
                case kAudioDevicePropertyIsHidden:
                case kAudioDevicePropertyPreferredChannelsForStereo:
                case kAudioDevicePropertyPreferredChannelLayout:
                case kAudioDevicePropertyZeroTimeStampPeriod:
                case kAudioDevicePropertyClockAlgorithm:
                case kAudioDevicePropertyClockIsStable:
                    return true;
                default: return false;
            }
        case kObjectID_Stream_Output:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioStreamPropertyIsActive:
                case kAudioStreamPropertyDirection:
                case kAudioStreamPropertyTerminalType:
                case kAudioStreamPropertyStartingChannel:
                case kAudioStreamPropertyLatency:
                case kAudioStreamPropertyVirtualFormat:
                case kAudioStreamPropertyAvailableVirtualFormats:
                case kAudioStreamPropertyPhysicalFormat:
                case kAudioStreamPropertyAvailablePhysicalFormats:
                    return true;
                default: return false;
            }
        case kObjectID_Volume_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioControlPropertyScope:
                case kAudioControlPropertyElement:
                case kAudioLevelControlPropertyScalarValue:
                case kAudioLevelControlPropertyDecibelValue:
                case kAudioLevelControlPropertyDecibelRange:
                case kAudioLevelControlPropertyConvertScalarToDecibels:
                case kAudioLevelControlPropertyConvertDecibelsToScalar:
                    return true;
                default: return false;
            }
        case kObjectID_Mute_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioControlPropertyScope:
                case kAudioControlPropertyElement:
                case kAudioBooleanControlPropertyValue:
                    return true;
                default: return false;
            }
    }
    return false;
}

static OSStatus Yupei_IsPropertySettable(AudioServerPlugInDriverRef d, AudioObjectID obj, pid_t pid,
                                         const AudioObjectPropertyAddress *addr, Boolean *out) {
    (void)d; (void)pid;
    if (!addr || !out) return kAudioHardwareIllegalOperationError;
    *out = false;
    if (obj == kObjectID_Volume_Master &&
        (addr->mSelector == kAudioLevelControlPropertyScalarValue ||
         addr->mSelector == kAudioLevelControlPropertyDecibelValue)) {
        *out = true;
    } else if (obj == kObjectID_Mute_Master && addr->mSelector == kAudioBooleanControlPropertyValue) {
        *out = true;
    }
    return kAudioHardwareNoError;
}

static OSStatus Yupei_GetPropertyDataSize(AudioServerPlugInDriverRef d, AudioObjectID obj, pid_t pid,
                                          const AudioObjectPropertyAddress *addr, UInt32 qSize, const void *qData,
                                          UInt32 *outSize) {
    (void)d; (void)pid; (void)qSize; (void)qData;
    if (!addr || !outSize) return kAudioHardwareIllegalOperationError;
    AudioObjectPropertySelector s = addr->mSelector;
    switch (obj) {
        case kObjectID_PlugIn:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioPlugInPropertyTranslateUIDToDevice:
                    *outSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioObjectPropertyManufacturer:
                case kAudioPlugInPropertyResourceBundle:
                    *outSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwnedObjects:
                case kAudioPlugInPropertyDeviceList:
                    *outSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Device:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioDevicePropertyTransportType:
                case kAudioDevicePropertyClockDomain:
                case kAudioDevicePropertyDeviceIsAlive:
                case kAudioDevicePropertyDeviceIsRunning:
                case kAudioDevicePropertyDeviceCanBeDefaultDevice:
                case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
                case kAudioDevicePropertyLatency:
                case kAudioDevicePropertySafetyOffset:
                case kAudioDevicePropertyIsHidden:
                case kAudioDevicePropertyZeroTimeStampPeriod:
                case kAudioDevicePropertyClockAlgorithm:
                case kAudioDevicePropertyClockIsStable:
                    *outSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioObjectPropertyName:
                case kAudioObjectPropertyManufacturer:
                case kAudioDevicePropertyDeviceUID:
                case kAudioDevicePropertyModelUID:
                    *outSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioDevicePropertyRelatedDevices:
                    *outSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioDevicePropertyStreams:
                    *outSize = (addr->mScope == kAudioObjectPropertyScopeInput) ? 0 : sizeof(AudioObjectID);
                    return kAudioHardwareNoError;
                case kAudioObjectPropertyControlList:
                    *outSize = (addr->mScope == kAudioObjectPropertyScopeInput) ? 0 : (2 * sizeof(AudioObjectID));
                    return kAudioHardwareNoError;
                case kAudioObjectPropertyOwnedObjects:
                    *outSize = (addr->mScope == kAudioObjectPropertyScopeInput) ? 0 : (3 * sizeof(AudioObjectID));
                    return kAudioHardwareNoError;
                case kAudioDevicePropertyNominalSampleRate:
                    *outSize = sizeof(Float64); return kAudioHardwareNoError;
                case kAudioDevicePropertyAvailableNominalSampleRates:
                    *outSize = sizeof(AudioValueRange); return kAudioHardwareNoError;
                case kAudioDevicePropertyPreferredChannelsForStereo:
                    *outSize = 2 * sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyPreferredChannelLayout:
                    *outSize = (UInt32)(offsetof(AudioChannelLayout, mChannelDescriptions) + 2 * sizeof(AudioChannelDescription));
                    return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Stream_Output:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioStreamPropertyIsActive:
                case kAudioStreamPropertyDirection:
                case kAudioStreamPropertyTerminalType:
                case kAudioStreamPropertyStartingChannel:
                case kAudioStreamPropertyLatency:
                    *outSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioStreamPropertyVirtualFormat:
                case kAudioStreamPropertyPhysicalFormat:
                    *outSize = sizeof(AudioStreamBasicDescription); return kAudioHardwareNoError;
                case kAudioStreamPropertyAvailableVirtualFormats:
                case kAudioStreamPropertyAvailablePhysicalFormats:
                    *outSize = sizeof(AudioStreamRangedDescription); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Volume_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioControlPropertyScope:
                case kAudioControlPropertyElement:
                    *outSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyScalarValue:
                case kAudioLevelControlPropertyDecibelValue:
                case kAudioLevelControlPropertyConvertScalarToDecibels:
                case kAudioLevelControlPropertyConvertDecibelsToScalar:
                    *outSize = sizeof(Float32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyDecibelRange:
                    *outSize = sizeof(AudioValueRange); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Mute_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                case kAudioObjectPropertyClass:
                case kAudioObjectPropertyOwner:
                case kAudioControlPropertyScope:
                case kAudioControlPropertyElement:
                case kAudioBooleanControlPropertyValue:
                    *outSize = sizeof(UInt32); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
    }
    return kAudioHardwareBadObjectError;
}

static OSStatus Yupei_GetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID obj, pid_t pid,
                                      const AudioObjectPropertyAddress *addr, UInt32 qSize, const void *qData,
                                      UInt32 inDataSize, UInt32 *outDataSize, void *outData) {
    (void)d; (void)pid;
    if (!addr || !outDataSize || !outData) return kAudioHardwareIllegalOperationError;
    AudioObjectPropertySelector s = addr->mSelector;
    switch (obj) {
        case kObjectID_PlugIn:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                    *(AudioClassID *)outData = kAudioObjectClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyClass:
                    *(AudioClassID *)outData = kAudioPlugInClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwner:
                    *(AudioObjectID *)outData = kAudioObjectUnknown; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioObjectPropertyManufacturer:
                    *(CFStringRef *)outData = CFSTR("Xiaomi"); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioPlugInPropertyResourceBundle:
                    *(CFStringRef *)outData = CFSTR(""); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwnedObjects:
                case kAudioPlugInPropertyDeviceList:
                    *(AudioObjectID *)outData = kObjectID_Device; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioPlugInPropertyTranslateUIDToDevice:
                    if (qSize == sizeof(CFStringRef) && qData && CFEqual(*(const CFStringRef *)qData, CFSTR("yupei-builtin-speaker")))
                        *(AudioObjectID *)outData = kObjectID_Device;
                    else
                        *(AudioObjectID *)outData = kAudioObjectUnknown;
                    *outDataSize = sizeof(AudioObjectID);
                    return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Device:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                    *(AudioClassID *)outData = kAudioObjectClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyClass:
                    *(AudioClassID *)outData = kAudioDeviceClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwner:
                    *(AudioObjectID *)outData = kObjectID_PlugIn; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioObjectPropertyName:
                    *(CFStringRef *)outData = CFSTR("Xiaomi Pad 8 Speakers"); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioObjectPropertyManufacturer:
                    *(CFStringRef *)outData = CFSTR("Xiaomi"); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioDevicePropertyDeviceUID:
                    *(CFStringRef *)outData = CFSTR("yupei-builtin-speaker"); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioDevicePropertyModelUID:
                    *(CFStringRef *)outData = CFSTR("yupei-speaker-model"); *outDataSize = sizeof(CFStringRef); return kAudioHardwareNoError;
                case kAudioDevicePropertyTransportType:
                    *(UInt32 *)outData = kAudioDeviceTransportTypeBuiltIn; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyRelatedDevices:
                    *(AudioObjectID *)outData = kObjectID_Device; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioDevicePropertyClockDomain:
                    *(UInt32 *)outData = 0; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyDeviceIsAlive:
                    *(UInt32 *)outData = 1; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyDeviceIsRunning:
                    pthread_mutex_lock(&gLock);
                    *(UInt32 *)outData = gIOClients > 0 ? 1 : 0;
                    pthread_mutex_unlock(&gLock);
                    *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyDeviceCanBeDefaultDevice:
                case kAudioDevicePropertyDeviceCanBeDefaultSystemDevice:
                    *(UInt32 *)outData = (addr->mScope == kAudioObjectPropertyScopeInput) ? 0 : 1;
                    *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyLatency:
                case kAudioDevicePropertySafetyOffset:
                case kAudioDevicePropertyIsHidden:
                    *(UInt32 *)outData = 0; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyZeroTimeStampPeriod:
                    *(UInt32 *)outData = kRingBufferFrames; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyClockAlgorithm:
                    *(UInt32 *)outData = kAudioDeviceClockAlgorithmSimpleIIR; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyClockIsStable:
                    *(UInt32 *)outData = 1; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioDevicePropertyStreams:
                    if (addr->mScope == kAudioObjectPropertyScopeInput || inDataSize < sizeof(AudioObjectID)) {
                        *outDataSize = 0; return kAudioHardwareNoError;
                    }
                    *(AudioObjectID *)outData = kObjectID_Stream_Output;
                    *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioObjectPropertyControlList: {
                    if (addr->mScope == kAudioObjectPropertyScopeInput) { *outDataSize = 0; return kAudioHardwareNoError; }
                    AudioObjectID list[2] = { kObjectID_Volume_Master, kObjectID_Mute_Master };
                    UInt32 n = inDataSize / sizeof(AudioObjectID);
                    if (n > 2) n = 2;
                    memcpy(outData, list, n * sizeof(AudioObjectID));
                    *outDataSize = n * sizeof(AudioObjectID);
                    return kAudioHardwareNoError;
                }
                case kAudioObjectPropertyOwnedObjects: {
                    if (addr->mScope == kAudioObjectPropertyScopeInput) { *outDataSize = 0; return kAudioHardwareNoError; }
                    AudioObjectID list[3] = { kObjectID_Stream_Output, kObjectID_Volume_Master, kObjectID_Mute_Master };
                    UInt32 n = inDataSize / sizeof(AudioObjectID);
                    if (n > 3) n = 3;
                    memcpy(outData, list, n * sizeof(AudioObjectID));
                    *outDataSize = n * sizeof(AudioObjectID);
                    return kAudioHardwareNoError;
                }
                case kAudioDevicePropertyNominalSampleRate:
                    *(Float64 *)outData = kSampleRate; *outDataSize = sizeof(Float64); return kAudioHardwareNoError;
                case kAudioDevicePropertyAvailableNominalSampleRates: {
                    AudioValueRange r = { kSampleRate, kSampleRate };
                    *(AudioValueRange *)outData = r; *outDataSize = sizeof(AudioValueRange); return kAudioHardwareNoError;
                }
                case kAudioDevicePropertyPreferredChannelsForStereo: {
                    UInt32 ch[2] = { 1, 2 };
                    memcpy(outData, ch, sizeof(ch)); *outDataSize = sizeof(ch); return kAudioHardwareNoError;
                }
                case kAudioDevicePropertyPreferredChannelLayout: {
                    UInt32 need = (UInt32)(offsetof(AudioChannelLayout, mChannelDescriptions) + 2 * sizeof(AudioChannelDescription));
                    if (inDataSize < need) return kAudioHardwareBadPropertySizeError;
                    AudioChannelLayout *cl = (AudioChannelLayout *)outData;
                    memset(cl, 0, need);
                    cl->mChannelLayoutTag = kAudioChannelLayoutTag_UseChannelDescriptions;
                    cl->mNumberChannelDescriptions = 2;
                    cl->mChannelDescriptions[0].mChannelLabel = kAudioChannelLabel_Left;
                    cl->mChannelDescriptions[1].mChannelLabel = kAudioChannelLabel_Right;
                    *outDataSize = need;
                    return kAudioHardwareNoError;
                }
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Stream_Output:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                    *(AudioClassID *)outData = kAudioObjectClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyClass:
                    *(AudioClassID *)outData = kAudioStreamClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwner:
                    *(AudioObjectID *)outData = kObjectID_Device; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioStreamPropertyIsActive:
                    *(UInt32 *)outData = 1; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioStreamPropertyDirection:
                    *(UInt32 *)outData = 0; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError; // 0 = output
                case kAudioStreamPropertyTerminalType:
                    *(UInt32 *)outData = kAudioStreamTerminalTypeSpeaker; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioStreamPropertyStartingChannel:
                    *(UInt32 *)outData = 1; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioStreamPropertyLatency:
                    *(UInt32 *)outData = 0; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioStreamPropertyVirtualFormat:
                case kAudioStreamPropertyPhysicalFormat:
                    fillStreamDesc((AudioStreamBasicDescription *)outData);
                    *outDataSize = sizeof(AudioStreamBasicDescription); return kAudioHardwareNoError;
                case kAudioStreamPropertyAvailableVirtualFormats:
                case kAudioStreamPropertyAvailablePhysicalFormats: {
                    AudioStreamRangedDescription rd;
                    fillStreamDesc(&rd.mFormat);
                    rd.mSampleRateRange.mMinimum = kSampleRate;
                    rd.mSampleRateRange.mMaximum = kSampleRate;
                    *(AudioStreamRangedDescription *)outData = rd;
                    *outDataSize = sizeof(AudioStreamRangedDescription); return kAudioHardwareNoError;
                }
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Volume_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                    *(AudioClassID *)outData = kAudioLevelControlClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyClass:
                    *(AudioClassID *)outData = kAudioVolumeControlClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwner:
                    *(AudioObjectID *)outData = kObjectID_Device; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioControlPropertyScope:
                    *(AudioObjectPropertyScope *)outData = kAudioObjectPropertyScopeOutput; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioControlPropertyElement:
                    *(AudioObjectPropertyElement *)outData = kAudioObjectPropertyElementMain; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyScalarValue:
                    pthread_mutex_lock(&gLock);
                    *(Float32 *)outData = gVolumeScalar;
                    pthread_mutex_unlock(&gLock);
                    *outDataSize = sizeof(Float32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyDecibelValue:
                    pthread_mutex_lock(&gLock);
                    *(Float32 *)outData = scalarToDb(gVolumeScalar);
                    pthread_mutex_unlock(&gLock);
                    *outDataSize = sizeof(Float32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyDecibelRange: {
                    AudioValueRange r = { kMinVolumeDb, kMaxVolumeDb };
                    *(AudioValueRange *)outData = r; *outDataSize = sizeof(AudioValueRange); return kAudioHardwareNoError;
                }
                case kAudioLevelControlPropertyConvertScalarToDecibels:
                    *(Float32 *)outData = scalarToDb(*(Float32 *)outData);
                    *outDataSize = sizeof(Float32); return kAudioHardwareNoError;
                case kAudioLevelControlPropertyConvertDecibelsToScalar:
                    *(Float32 *)outData = dbToScalar(*(Float32 *)outData);
                    *outDataSize = sizeof(Float32); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
        case kObjectID_Mute_Master:
            switch (s) {
                case kAudioObjectPropertyBaseClass:
                    *(AudioClassID *)outData = kAudioBooleanControlClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyClass:
                    *(AudioClassID *)outData = kAudioMuteControlClassID; *outDataSize = sizeof(AudioClassID); return kAudioHardwareNoError;
                case kAudioObjectPropertyOwner:
                    *(AudioObjectID *)outData = kObjectID_Device; *outDataSize = sizeof(AudioObjectID); return kAudioHardwareNoError;
                case kAudioControlPropertyScope:
                    *(AudioObjectPropertyScope *)outData = kAudioObjectPropertyScopeOutput; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioControlPropertyElement:
                    *(AudioObjectPropertyElement *)outData = kAudioObjectPropertyElementMain; *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                case kAudioBooleanControlPropertyValue:
                    pthread_mutex_lock(&gLock);
                    *(UInt32 *)outData = gMute;
                    pthread_mutex_unlock(&gLock);
                    *outDataSize = sizeof(UInt32); return kAudioHardwareNoError;
                default: return kAudioHardwareUnknownPropertyError;
            }
    }
    return kAudioHardwareBadObjectError;
}

static OSStatus Yupei_SetPropertyData(AudioServerPlugInDriverRef d, AudioObjectID obj, pid_t pid,
                                      const AudioObjectPropertyAddress *addr, UInt32 qSize, const void *qData,
                                      UInt32 inDataSize, const void *inData) {
    (void)d; (void)pid; (void)qSize; (void)qData;
    if (!addr || !inData) return kAudioHardwareIllegalOperationError;
    if (obj == kObjectID_Volume_Master) {
        if (addr->mSelector == kAudioLevelControlPropertyScalarValue && inDataSize == sizeof(Float32)) {
            Float32 v = *(const Float32 *)inData;
            if (v < 0.0f) v = 0.0f;
            if (v > 1.0f) v = 1.0f;
            pthread_mutex_lock(&gLock);
            gVolumeScalar = v;
            pthread_mutex_unlock(&gLock);
            notifyChanged(kObjectID_Volume_Master, kAudioLevelControlPropertyScalarValue, kAudioObjectPropertyScopeGlobal);
            notifyChanged(kObjectID_Volume_Master, kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal);
            return kAudioHardwareNoError;
        }
        if (addr->mSelector == kAudioLevelControlPropertyDecibelValue && inDataSize == sizeof(Float32)) {
            Float32 v = dbToScalar(*(const Float32 *)inData);
            pthread_mutex_lock(&gLock);
            gVolumeScalar = v;
            pthread_mutex_unlock(&gLock);
            notifyChanged(kObjectID_Volume_Master, kAudioLevelControlPropertyScalarValue, kAudioObjectPropertyScopeGlobal);
            notifyChanged(kObjectID_Volume_Master, kAudioLevelControlPropertyDecibelValue, kAudioObjectPropertyScopeGlobal);
            return kAudioHardwareNoError;
        }
    } else if (obj == kObjectID_Mute_Master && addr->mSelector == kAudioBooleanControlPropertyValue && inDataSize == sizeof(UInt32)) {
        UInt32 m = (*(const UInt32 *)inData) ? 1 : 0;
        pthread_mutex_lock(&gLock);
        gMute = m;
        pthread_mutex_unlock(&gLock);
        notifyChanged(kObjectID_Mute_Master, kAudioBooleanControlPropertyValue, kAudioObjectPropertyScopeGlobal);
        return kAudioHardwareNoError;
    }
    return kAudioHardwareUnsupportedOperationError;
}

static OSStatus Yupei_StartIO(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid) {
    (void)d; (void)dev; (void)cid;
    pthread_mutex_lock(&gLock);
    if (gIOClients == 0) {
        gIOStartHost = mach_absolute_time();
        gIOSeed++;
    }
    gIOClients++;
    pthread_mutex_unlock(&gLock);
    notifyChanged(kObjectID_Device, kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal);
    return kAudioHardwareNoError;
}

static OSStatus Yupei_StopIO(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid) {
    (void)d; (void)dev; (void)cid;
    pthread_mutex_lock(&gLock);
    if (gIOClients > 0) gIOClients--;
    pthread_mutex_unlock(&gLock);
    notifyChanged(kObjectID_Device, kAudioDevicePropertyDeviceIsRunning, kAudioObjectPropertyScopeGlobal);
    return kAudioHardwareNoError;
}

static OSStatus Yupei_GetZeroTimeStamp(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid,
                                       Float64 *outSampleTime, UInt64 *outHostTime, UInt64 *outSeed) {
    (void)d; (void)dev; (void)cid;
    UInt64 now = mach_absolute_time();
    Float64 elapsed = (now > gIOStartHost) ? (Float64)(now - gIOStartHost) : 0.0;
    UInt64 cycles = (gHostTicksPerFrame > 0.0) ? (UInt64)((elapsed / gHostTicksPerFrame) / (Float64)kRingBufferFrames) : 0;
    *outSampleTime = (Float64)(cycles * kRingBufferFrames);
    *outHostTime   = gIOStartHost + (UInt64)((Float64)(cycles * kRingBufferFrames) * gHostTicksPerFrame);
    *outSeed       = gIOSeed;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_WillDoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid,
                                        UInt32 op, Boolean *outWillDo, Boolean *outInPlace) {
    (void)d; (void)dev; (void)cid;
    *outWillDo = (op == kAudioServerPlugInIOOperationWriteMix);
    *outInPlace = true;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_BeginIOOperation(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid,
                                       UInt32 op, UInt32 nframes, const AudioServerPlugInIOCycleInfo *ci) {
    (void)d; (void)dev; (void)cid; (void)op; (void)nframes; (void)ci;
    return kAudioHardwareNoError;
}

static OSStatus Yupei_DoIOOperation(AudioServerPlugInDriverRef d, AudioObjectID dev, AudioObjectID stream,
                                    UInt32 cid, UInt32 op, UInt32 nframes, const AudioServerPlugInIOCycleInfo *ci,
                                    void *ioMain, void *ioSec) {
    (void)d; (void)dev; (void)stream; (void)cid; (void)op; (void)nframes; (void)ci; (void)ioMain; (void)ioSec;
    // Future: copy ioMain PCM frames into ADSP AudioReach + 4x SIA9187 kernel ring buffer.
    return kAudioHardwareNoError;
}

static OSStatus Yupei_EndIOOperation(AudioServerPlugInDriverRef d, AudioObjectID dev, UInt32 cid,
                                     UInt32 op, UInt32 nframes, const AudioServerPlugInIOCycleInfo *ci) {
    (void)d; (void)dev; (void)cid; (void)op; (void)nframes; (void)ci;
    return kAudioHardwareNoError;
}

static AudioServerPlugInDriverInterface gDriverInterface = {
    NULL,
    Yupei_QueryInterface,
    Yupei_AddRef,
    Yupei_Release,
    Yupei_Initialize,
    Yupei_CreateDevice,
    Yupei_DestroyDevice,
    Yupei_AddDeviceClient,
    Yupei_RemoveDeviceClient,
    Yupei_PerformDeviceConfigurationChange,
    Yupei_AbortDeviceConfigurationChange,
    Yupei_HasProperty,
    Yupei_IsPropertySettable,
    Yupei_GetPropertyDataSize,
    Yupei_GetPropertyData,
    Yupei_SetPropertyData,
    Yupei_StartIO,
    Yupei_StopIO,
    Yupei_GetZeroTimeStamp,
    Yupei_WillDoIOOperation,
    Yupei_BeginIOOperation,
    Yupei_DoIOOperation,
    Yupei_EndIOOperation,
};

static AudioServerPlugInDriverInterface *gDriverInterfacePtr = &gDriverInterface;

__attribute__((visibility("default")))
void *YupeiAudioFactory(CFAllocatorRef inAllocator, CFUUIDRef inRequestedTypeUUID) {
    (void)inAllocator;
    if (CFEqual(inRequestedTypeUUID, kAudioServerPlugInTypeUUID)) {
        return &gDriverInterfacePtr;
    }
    return NULL;
}
'''


def run(*cmd):
    print('+', ' '.join(str(c) for c in cmd), flush=True)
    subprocess.run([str(c) for c in cmd], check=True)


def output_of(*cmd) -> str:
    return subprocess.run([str(c) for c in cmd], check=True, capture_output=True, text=True).stdout


def cdhash_of(binary: Path) -> str:
    data = binary.read_bytes()
    magic = struct.unpack_from('<I', data, 0)[0]
    assert magic == 0xfeedfacf
    ncmds = struct.unpack_from('<I', data, 16)[0]
    off = 32
    sig_off = sig_sz = 0
    for _ in range(ncmds):
        cmd, cmdsize = struct.unpack_from('<II', data, off)
        if cmd == 0x1d:
            sig_off, sig_sz = struct.unpack_from('<II', data, off + 8)
            break
        off += cmdsize
    assert sig_off and sig_sz
    sb = data[sig_off:sig_off + sig_sz]
    sb_magic, _, count = struct.unpack_from('>III', sb, 0)
    assert sb_magic == 0xfade0cc0
    cdhash = None
    for i in range(count):
        slot_type, slot_off = struct.unpack_from('>II', sb, 12 + i * 8)
        if slot_type == 0:
            cd_magic, cd_len = struct.unpack_from('>II', sb, slot_off)
            assert cd_magic == 0xfade0c02
            cd = sb[slot_off:slot_off + cd_len]
            assert cd[37] == 2 and cd[39] == 12, f'Expected SHA-256 4K, got hash={cd[37]} page_log2={cd[39]}'
            cdhash = hashlib.sha256(cd).hexdigest()[:40]
            break
    assert cdhash
    out = subprocess.run(['codesign', '-dvvv', str(binary)], capture_output=True, text=True, check=True)
    m = re.search(r'^CDHash=([0-9a-fA-F]{40})', out.stdout + '\n' + out.stderr, re.MULTILINE)
    if m:
        assert m.group(1).lower() == cdhash
    return cdhash


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--work', type=Path, required=True)
    ap.add_argument('--out', type=Path, required=True)
    args = ap.parse_args()

    sdk = Path(output_of('xcrun', '--sdk', 'macosx', '--show-sdk-path').strip())
    sdk_ver = output_of('xcrun', '--sdk', 'macosx', '--show-sdk-version').strip()
    cc = Path(output_of('xcrun', '-f', 'clang').strip())
    ld = Path(output_of('xcrun', '-f', 'ld').strip())

    args.work.mkdir(parents=True, exist_ok=True)
    src = args.work / f'{NAME}.c'
    obj = args.work / f'{NAME}.o'
    src.write_text(YUPEI_AUDIO_C)

    shutil.rmtree(args.out, ignore_errors=True)
    bundle = args.out / BUNDLE_REL
    binary = bundle / 'Contents/MacOS' / NAME
    binary.parent.mkdir(parents=True, exist_ok=True)

    run(cc, '-target', 'arm64e-apple-macos14.0', '-isysroot', sdk,
        '-Wall', '-Wextra', '-Werror', '-O2', '-fblocks', '-c', src, '-o', obj)
    run(ld, '-arch', 'arm64e', '-platform_version', 'macos', '14.0', sdk_ver,
        '-syslibroot', sdk, '-bundle', '-o', binary, obj,
        '-framework', 'CoreAudio', '-framework', 'CoreFoundation', '-lSystem')
    binary.chmod(0o755)

    info = {
        'CFBundleDevelopmentRegion': 'en',
        'CFBundleExecutable': NAME,
        'CFBundleIdentifier': BUNDLE_ID,
        'CFBundleInfoDictionaryVersion': '6.0',
        'CFBundleName': NAME,
        'CFBundlePackageType': 'BNDL',
        'CFBundleShortVersionString': '1.0',
        'CFBundleVersion': '1',
        'CFBundleSupportedPlatforms': ['MacOSX'],
        'CFPlugInFactories': {FACTORY_UUID: 'YupeiAudioFactory'},
        'CFPlugInTypes': {PLUGIN_TYPE_UUID: [FACTORY_UUID]},
        'LSMinimumSystemVersion': '14.0',
    }
    info_path = bundle / 'Contents/Info.plist'
    info_path.write_bytes(plistlib.dumps(info))
    info_path.chmod(0o644)

    run('codesign', '--force', '--sign', '-', '--pagesize', '4096', '--identifier', BUNDLE_ID, bundle)
    run('codesign', '--verify', '--deep', '--strict', bundle)
    run('lipo', '-archs', binary)

    trust = {
        'pagesize': 4096,
        'driver_rel': f'{BUNDLE_REL}/Contents/MacOS/{NAME}',
        'cdhash': cdhash_of(binary),
        'sha256': hashlib.sha256(binary.read_bytes()).hexdigest(),
    }
    (args.out / 'audio-trust.json').write_text(json.dumps(trust, indent=2) + '\n')
    print(json.dumps(trust, indent=2))


if __name__ == '__main__':
    main()
