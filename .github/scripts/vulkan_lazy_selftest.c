/*
 * Self-test for the lazily bound Vulkan loader (libvulkan-1.a) that static builds link instead of
 * importing vulkan-1.dll. Built and run by vulkan_lazy_selftest.sh.
 *
 * Compiled with -DMOCK_LOADER this file is a mock vulkan-1.dll whose functions report the
 * arguments they received, with -DBLOCKED_LOADER a vulkan-1.dll that refuses to load. Compiled
 * without either, it is the test program:
 *
 *   selftest.exe mock   The mock DLL sits next to the program. Every argument register, the
 *                       stack arguments and the return value must survive both the first call
 *                       (which binds the function) and later calls (which go straight to it).
 *   selftest.exe none   The DLL that refuses to load sits next to the program. Windows stops
 *                       searching there, so the machine looks like one without a Vulkan runtime:
 *                       the functions must fail the way a loader without drivers does.
 *   selftest.exe system Nothing next to the program: whatever the machine has. A system loader
 *                       must answer; without one this is the same as "none".
 *   selftest.exe real   A real loader is next to the program and a driver is installed: an
 *                       instance and a logical device must come up.
 */
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <windows.h>

#define MOCK_VERSION 0x00abcdefu
#define MOCK_POINTER ((void *) (uintptr_t) 0x1122334455667788ull)

#if defined(BLOCKED_LOADER)

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID reserved)
{
    (void) instance;
    (void) reason;
    (void) reserved;
    return FALSE; /* LoadLibrary fails, and Windows does not look for another vulkan-1.dll */
}

#elif defined(MOCK_LOADER)

__declspec(dllexport) int32_t vkEnumerateInstanceVersion(uint32_t *version)
{
    *version = MOCK_VERSION;
    return 0;
}

__declspec(dllexport) void *vkGetInstanceProcAddr(void *instance, const char *name)
{
    return !instance && !strcmp(name, "mock") ? MOCK_POINTER : NULL;
}

__declspec(dllexport) void vkCmdCopyBufferToImage(uint64_t a, uint64_t b, uint64_t c, uint64_t d,
                                                  uint64_t e, uint64_t f, uint64_t *sum)
{
    *sum = a + 3 * b + 5 * c + 7 * d + 11 * e + 13 * f;
}

__declspec(dllexport) void vkCmdSetBlendConstants(float a, float b, float c, float d, float e, double f, double *sum)
{
    *sum = a + 3.0 * b + 5.0 * c + 7.0 * d + 11.0 * e + 13.0 * f;
}

__declspec(dllexport) void vkCmdSetDepthBias(float *out, float a, float b, float c)
{
    out[0] = a;
    out[1] = b;
    out[2] = c;
}

#else /* the test program */

#include <vulkan/vulkan_core.h>

static int failures;

static void check(int ok, const char *what)
{
    printf("  %s %s\n", ok ? "ok  " : "FAIL", what);
    fflush(stdout);
    failures += !ok;
}

/*
 * The mock's functions under their own prototypes: only the calling convention matters to a thunk,
 * so these exercise argument layouts that no real Vulkan function has.
 */
void *thunk_pointer(void *instance, const char *name) __asm__("vkGetInstanceProcAddr");
void thunk_integers(uint64_t a, uint64_t b, uint64_t c, uint64_t d, uint64_t e, uint64_t f, uint64_t *sum)
    __asm__("vkCmdCopyBufferToImage");
void thunk_floats(float a, float b, float c, float d, float e, double f, double *sum)
    __asm__("vkCmdSetBlendConstants");
void thunk_mixed(float *out, float a, float b, float c) __asm__("vkCmdSetDepthBias");

static void test_mock(void)
{
    /* Twice: the first round binds every function, the second one calls through the bound slots. */
    for (int round = 1; round <= 2; round++) {
        printf("mock vulkan-1.dll, round %d:\n", round);

        uint32_t version = 0;
        check(vkEnumerateInstanceVersion(&version) == VK_SUCCESS && version == MOCK_VERSION,
              "one pointer argument and a 32-bit return value");
        check(thunk_pointer(NULL, "mock") == MOCK_POINTER,
              "a 64-bit return value");

        uint64_t isum = 0;
        thunk_integers(1, 20, 300, 4000, 50000, 600000, &isum);
        check(isum == 1 + 3 * 20 + 5 * 300 + 7 * 4000 + 11 * 50000 + 13 * 600000,
              "four integer registers and three stack arguments");

        double fsum = 0;
        thunk_floats(1.0f, 2.0f, 4.0f, 8.0f, 16.0f, 32.0, &fsum);
        check(fsum == 1 + 3 * 2 + 5 * 4 + 7 * 8 + 11 * 16 + 13 * 32,
              "four floating point registers and three stack arguments");

        float mixed[3] = { 0 };
        thunk_mixed(mixed, 1.5f, -2.5f, 3.5f);
        check(mixed[0] == 1.5f && mixed[1] == -2.5f && mixed[2] == 3.5f,
              "an integer register followed by three floating point registers");

        /* Functions the mock does not export stand for a vulkan-1.dll older than the caller. */
        check(vkDeviceWaitIdle(VK_NULL_HANDLE) == VK_ERROR_INITIALIZATION_FAILED,
              "a function missing from the DLL fails the call");
        check(vkGetDeviceProcAddr(VK_NULL_HANDLE, "vkDeviceWaitIdle") == NULL,
              "vkGetDeviceProcAddr missing from the DLL returns NULL");
    }
}

static void test_without_runtime(void)
{
    printf("no Vulkan runtime:\n");

    uint32_t version = 0, count = 99;
    check(vkEnumerateInstanceVersion(&version) == VK_SUCCESS && version == VK_HEADER_VERSION_COMPLETE,
          "vkEnumerateInstanceVersion reports the header version");
    check(vkEnumerateInstanceLayerProperties(&count, NULL) == VK_SUCCESS && count == 0,
          "no instance layers");
    count = 99;
    check(vkEnumerateInstanceExtensionProperties(NULL, &count, NULL) == VK_SUCCESS && count == 0,
          "no instance extensions");

    VkInstanceCreateInfo info = { .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO };
    VkInstance instance = (VkInstance) (uintptr_t) 1;
    check(vkCreateInstance(&info, NULL, &instance) == VK_ERROR_INCOMPATIBLE_DRIVER && instance == VK_NULL_HANDLE,
          "vkCreateInstance fails with VK_ERROR_INCOMPATIBLE_DRIVER");

    PFN_vkCreateInstance create = (PFN_vkCreateInstance) vkGetInstanceProcAddr(NULL, "vkCreateInstance");
    check(create && create(&info, NULL, &instance) == VK_ERROR_INCOMPATIBLE_DRIVER,
          "vkGetInstanceProcAddr hands out the same vkCreateInstance");
    check(vkGetInstanceProcAddr(NULL, "vkDestroyInstance") == NULL,
          "vkGetInstanceProcAddr returns NULL for functions that need a driver");
    check(vkDeviceWaitIdle(VK_NULL_HANDLE) == VK_ERROR_INITIALIZATION_FAILED,
          "functions that need a device fail the call");
}

static void test_with_runtime(int need_driver)
{
    printf(need_driver ? "real Vulkan loader and driver:\n" : "the Vulkan runtime of this machine:\n");

    uint32_t version = 0;
    check(vkEnumerateInstanceVersion(&version) == VK_SUCCESS && version >= VK_API_VERSION_1_0,
          "vkEnumerateInstanceVersion answers");
    printf("       loader version %u.%u.%u\n", VK_API_VERSION_MAJOR(version), VK_API_VERSION_MINOR(version),
           VK_API_VERSION_PATCH(version));

    VkInstanceCreateInfo info = { .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO };
    VkInstance instance = VK_NULL_HANDLE;
    VkResult res = vkCreateInstance(&info, NULL, &instance);
    check(need_driver ? res == VK_SUCCESS : res == VK_SUCCESS || res < 0,
          need_driver ? "vkCreateInstance succeeds" : "vkCreateInstance returns");
    if (res != VK_SUCCESS) {
        printf("       no usable driver (VkResult %d)\n", (int) res);
        return;
    }

    VkPhysicalDevice devices[8];
    uint32_t count = 8;
    res = vkEnumeratePhysicalDevices(instance, &count, devices);
    check((res == VK_SUCCESS || res == VK_INCOMPLETE) && (count > 0 || !need_driver),
          need_driver ? "vkEnumeratePhysicalDevices finds a device" : "vkEnumeratePhysicalDevices answers");
    for (uint32_t i = 0; i < count; i++) {
        VkPhysicalDeviceProperties props;
        vkGetPhysicalDeviceProperties(devices[i], &props);
        printf("       device %u: %s\n", i, props.deviceName);
    }

    if (count > 0) {
        /* Queue family 0 with one queue is valid on every implementation. */
        float priority = 1.0f;
        VkDeviceQueueCreateInfo queue = {
            .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
            .queueCount = 1,
            .pQueuePriorities = &priority,
        };
        VkDeviceCreateInfo device_info = {
            .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
            .queueCreateInfoCount = 1,
            .pQueueCreateInfos = &queue,
        };
        VkDevice device = VK_NULL_HANDLE;
        res = vkCreateDevice(devices[0], &device_info, NULL, &device);
        check(res == VK_SUCCESS, "vkCreateDevice succeeds");
        if (res == VK_SUCCESS) {
            check(vkGetDeviceProcAddr(device, "vkDeviceWaitIdle") != NULL, "vkGetDeviceProcAddr answers");
            check(vkDeviceWaitIdle(device) == VK_SUCCESS, "vkDeviceWaitIdle succeeds");
            vkDestroyDevice(device, NULL);
        }
    }
    vkDestroyInstance(instance, NULL);
}

int main(int argc, char **argv)
{
    const char *mode = argc > 1 ? argv[1] : "";

    if (!strcmp(mode, "mock")) {
        test_mock();
    } else if (!strcmp(mode, "none") || !strcmp(mode, "system")) {
        /* The same lookup the lazy loader does, to know which behaviour to expect. */
        HMODULE runtime = LoadLibraryExW(L"vulkan-1.dll", NULL,
                                         LOAD_LIBRARY_SEARCH_APPLICATION_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32);
        if (!runtime)
            test_without_runtime();
        else if (!strcmp(mode, "system"))
            test_with_runtime(0);
        else
            check(0, "the vulkan-1.dll that refuses to load hides the system's loader");
    } else if (!strcmp(mode, "real")) {
        test_with_runtime(1);
    } else {
        fprintf(stderr, "usage: %s mock|none|system|real\n", argv[0]);
        return 2;
    }

    printf("%s\n", failures ? "FAILED" : "all checks passed");
    return failures ? 1 : 0;
}

#endif
