/* thumbtest: pide una miniatura a blackthumb.dll igual que lo hace el Explorador y la guarda como BMP.
 *
 *   thumbtest DLL ENTRADA.pdf SALIDA.bmp [LADO]     carga la biblioteca directamente
 *   thumbtest --registry .pdf ENTRADA.pdf SALIDA.bmp [LADO]
 *                                                   la busca en el registro, como Windows: sirve para
 *                                                   comprobar lo que escribe el instalador
 * Devuelve 0 si la miniatura sale; escribe «OK ancho alto» o el paso que ha fallado.
 */
#define COBJMACROS
#include <windows.h>
#include <objbase.h>
#include <shlwapi.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <wchar.h>

#include <propsys.h>
#include <thumbcache.h>

static const IID kIID_IThumbnailProvider =
    {0xe357fccd, 0xa995, 0x4576, {0xb0, 0x1f, 0x23, 0x46, 0x30, 0x15, 0x4e, 0x96}};
static const IID kIID_IInitializeWithStream =
    {0xb824b49d, 0x22ac, 0x4161, {0xac, 0x8a, 0x99, 0x16, 0xe8, 0xfa, 0x3f, 0x7f}};
static const CLSID kCLSID_BlackPdfThumbnail =
    {0x6b1f4e9a, 0x52c7, 0x4f0b, {0x9c, 0x0e, 0x3d, 0x8a, 0x2b, 0x7f, 0x51, 0xa4}};

typedef HRESULT(STDAPICALLTYPE *GetClassObject)(REFCLSID, REFIID, void **);
typedef HRESULT(STDAPICALLTYPE *CanUnloadNow)(void);

static int fail(const wchar_t *step, HRESULT result)
{
    wprintf(L"FALLO %ls 0x%08lx\n", step, (unsigned long)result);
    return 1;
}

static int save_bmp(HBITMAP bitmap, const wchar_t *path, LONG *width, LONG *height)
{
    BITMAP info;
    if (!GetObjectW(bitmap, sizeof info, &info))
        return 0;
    *width = info.bmWidth;
    *height = info.bmHeight;
    if (info.bmBitsPixel != 32 || info.bmBits == NULL)
        return 0; /* el Explorador pide una sección DIB de 32 bits por punto */
    BITMAPINFO header;
    ZeroMemory(&header, sizeof header);
    header.bmiHeader.biSize = sizeof(BITMAPINFOHEADER);
    header.bmiHeader.biWidth = info.bmWidth;
    header.bmiHeader.biHeight = info.bmHeight;
    header.bmiHeader.biPlanes = 1;
    header.bmiHeader.biBitCount = 24;
    header.bmiHeader.biCompression = BI_RGB;
    DWORD stride = ((DWORD)info.bmWidth * 3 + 3) & ~3u;
    DWORD size = stride * (DWORD)info.bmHeight;
    BYTE *pixels = (BYTE *)malloc(size);
    HDC screen = GetDC(NULL);
    int lines = pixels ? GetDIBits(screen, bitmap, 0, (UINT)info.bmHeight, pixels, &header, DIB_RGB_COLORS) : 0;
    ReleaseDC(NULL, screen);
    if (lines != info.bmHeight) {
        free(pixels);
        return 0;
    }
    BITMAPFILEHEADER file;
    ZeroMemory(&file, sizeof file);
    file.bfType = 0x4d42;
    file.bfOffBits = sizeof file + sizeof(BITMAPINFOHEADER);
    file.bfSize = file.bfOffBits + size;
    HANDLE out = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_NORMAL, NULL);
    DWORD written = 0;
    int ok = out != INVALID_HANDLE_VALUE && WriteFile(out, &file, sizeof file, &written, NULL)
             && WriteFile(out, &header.bmiHeader, sizeof(BITMAPINFOHEADER), &written, NULL)
             && WriteFile(out, pixels, size, &written, NULL);
    if (out != INVALID_HANDLE_VALUE)
        CloseHandle(out);
    free(pixels);
    return ok;
}

/* El CLSID que Windows usaría para las miniaturas de ese tipo: programa del tipo y, si no, el propio tipo. */
static int registered_class(const wchar_t *extension, CLSID *clsid)
{
    static const wchar_t *shellex = L"ShellEx\\{e357fccd-a995-4576-b01f-234630154e96}";
    wchar_t keys[3][512], value[128];
    wchar_t progid[256] = L"";
    DWORD size = sizeof progid;
    RegGetValueW(HKEY_CLASSES_ROOT, extension, NULL, RRF_RT_REG_SZ, NULL, progid, &size);
    _snwprintf(keys[0], 512, L"%ls\\%ls", progid[0] ? progid : L"BlackPDF.Document", shellex);
    _snwprintf(keys[1], 512, L"%ls\\%ls", extension, shellex);
    _snwprintf(keys[2], 512, L"SystemFileAssociations\\%ls\\%ls", extension, shellex);
    for (int i = 0; i < 3; i++) {
        size = sizeof value;
        if (RegGetValueW(HKEY_CLASSES_ROOT, keys[i], NULL, RRF_RT_REG_SZ, NULL, value, &size) == ERROR_SUCCESS
            && SUCCEEDED(CLSIDFromString(value, clsid))) {
            wprintf(L"registro: %ls = %ls\n", keys[i], value);
            return 1;
        }
    }
    return 0;
}

int wmain(int argc, wchar_t **argv)
{
    int by_registry = argc > 1 && wcscmp(argv[1], L"--registry") == 0;
    if (argc < 4 || (by_registry && argc < 5)) {
        wprintf(L"uso: thumbtest DLL ENTRADA SALIDA.bmp [LADO] | thumbtest --registry .ext ENTRADA SALIDA.bmp [LADO]\n");
        return 2;
    }
    const wchar_t *input = argv[by_registry ? 3 : 2];
    const wchar_t *output = argv[by_registry ? 4 : 3];
    int side_index = by_registry ? 5 : 4;
    UINT side = argc > side_index ? (UINT)_wtoi(argv[side_index]) : 256;

    HRESULT result = CoInitializeEx(NULL, COINIT_APARTMENTTHREADED);
    if (FAILED(result))
        return fail(L"CoInitializeEx", result);

    IThumbnailProvider *provider = NULL;
    HMODULE module = NULL;
    if (by_registry) {
        CLSID clsid;
        if (!registered_class(argv[2], &clsid))
            return fail(L"registro (no hay extension de miniaturas para ese tipo)", E_FAIL);
        result = CoCreateInstance(&clsid, NULL, CLSCTX_INPROC_SERVER, &kIID_IThumbnailProvider, (void **)&provider);
        if (FAILED(result))
            return fail(L"CoCreateInstance", result);
    } else {
        module = LoadLibraryW(argv[1]);
        if (module == NULL)
            return fail(L"LoadLibrary", HRESULT_FROM_WIN32(GetLastError()));
        GetClassObject get = (GetClassObject)(void *)GetProcAddress(module, "DllGetClassObject");
        if (get == NULL)
            return fail(L"DllGetClassObject (no exportada)", E_FAIL);
        IClassFactory *factory = NULL;
        result = get(&kCLSID_BlackPdfThumbnail, &IID_IClassFactory, (void **)&factory);
        if (FAILED(result))
            return fail(L"DllGetClassObject", result);
        IUnknown *wrong = NULL;
        if (get(&IID_IClassFactory, &IID_IClassFactory, (void **)&wrong) != CLASS_E_CLASSNOTAVAILABLE)
            return fail(L"otra clase deberia rechazarse", E_FAIL);
        result = IClassFactory_CreateInstance(factory, NULL, &kIID_IThumbnailProvider, (void **)&provider);
        IClassFactory_Release(factory);
        if (FAILED(result))
            return fail(L"CreateInstance", result);
    }

    HBITMAP bitmap = NULL;
    WTS_ALPHATYPE alpha = WTSAT_UNKNOWN;
    if (IThumbnailProvider_GetThumbnail(provider, side, &bitmap, &alpha) != E_UNEXPECTED || bitmap != NULL)
        return fail(L"sin archivo deberia fallar", E_FAIL);

    IInitializeWithStream *init = NULL;
    result = IThumbnailProvider_QueryInterface(provider, &kIID_IInitializeWithStream, (void **)&init);
    if (FAILED(result))
        return fail(L"QueryInterface IInitializeWithStream", result);
    IStream *stream = NULL;
    result = SHCreateStreamOnFileEx(input, STGM_READ | STGM_SHARE_DENY_NONE, 0, FALSE, NULL, &stream);
    if (FAILED(result))
        return fail(L"abrir el archivo", result);
    result = IInitializeWithStream_Initialize(init, stream, STGM_READ);
    if (FAILED(result))
        return fail(L"Initialize", result);
    if (SUCCEEDED(IInitializeWithStream_Initialize(init, stream, STGM_READ)))
        return fail(L"un segundo Initialize deberia fallar", E_FAIL);
    stream->lpVtbl->Release(stream);
    IInitializeWithStream_Release(init);

    result = IThumbnailProvider_GetThumbnail(provider, side, &bitmap, &alpha);
    int code = 0;
    if (FAILED(result) || bitmap == NULL) {
        code = fail(L"GetThumbnail", result);
    } else {
        LONG width = 0, height = 0;
        if (!save_bmp(bitmap, output, &width, &height))
            code = fail(L"guardar la imagen", E_FAIL);
        else if (width > (LONG)side || height > (LONG)side || (width != (LONG)side && height != (LONG)side))
            code = fail(L"el lado mayor no mide lo pedido", E_FAIL);
        else
            wprintf(L"OK %ld %ld alfa=%d\n", width, height, (int)alpha);
        DeleteObject(bitmap);
    }
    if (IThumbnailProvider_Release(provider) != 0)
        code = fail(L"quedan referencias", E_FAIL);
    if (module != NULL) {
        CanUnloadNow unload = (CanUnloadNow)(void *)GetProcAddress(module, "DllCanUnloadNow");
        if (unload == NULL || unload() != S_OK)
            code = fail(L"DllCanUnloadNow", E_FAIL);
    }
    CoUninitialize();
    return code;
}
