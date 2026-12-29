/* blackthumb: vista previa de los PDF en el Explorador de Windows.
 *
 * Con BlackPDF como programa de los PDF, el Explorador enseñaba su icono en vez del contenido del archivo
 * (lo que sí hace Adobe). Esta biblioteca es la «extensión de miniaturas» que Windows carga para pedirla:
 * recibe el archivo, se lo pasa a `BlackPDF.exe --thumbnail` (que pinta la primera página con el mismo motor
 * que el visor) y devuelve la imagen. No sabe nada de PDF: toda la lectura del documento ocurre en otro
 * proceso, así que un archivo dañado no puede tumbar al Explorador.
 *
 * Windows la carga en un proceso aparte (dllhost) y le entrega el archivo como IStream: se copia a un
 * temporal, se pinta y se borra. Se compila con native/thumb/build.py (MSVC o mingw-w64).
 */
#define COBJMACROS
#include <windows.h>
#include <objbase.h>
#include <shlwapi.h>
#include <stddef.h>
#include <string.h>
#include <wchar.h>

#include <propsys.h>
#include <thumbcache.h>

/* {6B1F4E9A-52C7-4F0B-9C0E-3D8A2B7F51A4}: la clase que registra el instalador. */
static const CLSID CLSID_BlackPdfThumbnail =
    {0x6b1f4e9a, 0x52c7, 0x4f0b, {0x9c, 0x0e, 0x3d, 0x8a, 0x2b, 0x7f, 0x51, 0xa4}};
static const IID kIID_IThumbnailProvider =
    {0xe357fccd, 0xa995, 0x4576, {0xb0, 0x1f, 0x23, 0x46, 0x30, 0x15, 0x4e, 0x96}};
static const IID kIID_IInitializeWithStream =
    {0xb824b49d, 0x22ac, 0x4161, {0xac, 0x8a, 0x99, 0x16, 0xe8, 0xfa, 0x3f, 0x7f}};

#define MAX_INPUT_BYTES (512ull * 1024ull * 1024ull) /* más grande: sin vista previa (copiarlo tardaría más que mirarlo) */
#define RENDER_TIMEOUT_MS 20000u
#define MIN_SIDE 16u
#define MAX_SIDE 2048u
#define PATH_CHARS 1024

static HINSTANCE g_module;
static LONG g_objects;
static LONG g_locks;
static LONG g_serial;

typedef struct Handler {
    IThumbnailProvider provider;
    IInitializeWithStream init;
    LONG refs;
    IStream *stream;
} Handler;

#define HANDLER_FROM_INIT(pointer) ((Handler *)((char *)(pointer) - offsetof(Handler, init)))

/* ---------- pintar con BlackPDF.exe ---------- */

static BOOL file_exists(const wchar_t *path)
{
    DWORD attributes = GetFileAttributesW(path);
    return attributes != INVALID_FILE_ATTRIBUTES && !(attributes & FILE_ATTRIBUTE_DIRECTORY);
}

/* BlackPDF.exe está junto a esta biblioteca o, en la instalación, una carpeta más arriba (_internal). */
static BOOL find_app(wchar_t *exe, wchar_t *folder)
{
    wchar_t base[PATH_CHARS];
    DWORD length = GetModuleFileNameW(g_module, base, PATH_CHARS);
    if (length == 0 || length >= PATH_CHARS)
        return FALSE;
    PathRemoveFileSpecW(base);
    for (int up = 0; up < 2; up++) {
        if (_snwprintf(exe, PATH_CHARS, L"%ls\\BlackPDF.exe", base) < 0)
            return FALSE;
        exe[PATH_CHARS - 1] = 0;
        if (file_exists(exe)) {
            wcsncpy(folder, base, PATH_CHARS - 1);
            folder[PATH_CHARS - 1] = 0;
            return TRUE;
        }
        PathRemoveFileSpecW(base);
    }
    return FALSE;
}

/* La extensión del archivo de verdad, si la corriente dice su nombre: decide con qué formato se abre. */
static void input_extension(IStream *stream, wchar_t *extension, size_t count)
{
    STATSTG stat;
    wcsncpy(extension, L".pdf", count);
    if (FAILED(stream->lpVtbl->Stat(stream, &stat, STATFLAG_DEFAULT)) || stat.pwcsName == NULL)
        return;
    const wchar_t *found = PathFindExtensionW(stat.pwcsName);
    size_t length = wcslen(found);
    if (length >= 2 && length <= 9) {
        BOOL plain = TRUE;
        for (size_t i = 1; i < length; i++)
            plain = plain && ((found[i] >= L'0' && found[i] <= L'9') || (found[i] >= L'a' && found[i] <= L'z')
                              || (found[i] >= L'A' && found[i] <= L'Z'));
        if (plain) {
            wcsncpy(extension, found, count - 1);
            extension[count - 1] = 0;
        }
    }
    CoTaskMemFree(stat.pwcsName);
}

/* Los métodos de IStream se llaman por su tabla virtual y no con las macros IStream_Read, IStream_Seek...:
   con las cabeceras de Windows, shlwapi.h anula en C la macro IStream_Read y declara en su lugar una función
   suya de tres argumentos que no dice cuánto ha leído. Compilaría con un aviso y no copiaría nunca nada. */
static HRESULT copy_stream(IStream *stream, const wchar_t *path)
{
    static const LARGE_INTEGER start = {{0, 0}};
    stream->lpVtbl->Seek(stream, start, STREAM_SEEK_SET, NULL);
    HANDLE file = CreateFileW(path, GENERIC_WRITE, 0, NULL, CREATE_ALWAYS, FILE_ATTRIBUTE_TEMPORARY, NULL);
    if (file == INVALID_HANDLE_VALUE)
        return HRESULT_FROM_WIN32(GetLastError());
    HRESULT result = S_OK;
    unsigned long long total = 0;
    BYTE *buffer = (BYTE *)HeapAlloc(GetProcessHeap(), 0, 1 << 16);
    if (buffer == NULL)
        result = E_OUTOFMEMORY;
    while (SUCCEEDED(result)) {
        ULONG got = 0;
        HRESULT read = stream->lpVtbl->Read(stream, buffer, 1 << 16, &got);
        if (FAILED(read)) {
            result = read;
            break;
        }
        if (got == 0)
            break;
        total += got;
        DWORD written = 0;
        if (total > MAX_INPUT_BYTES || !WriteFile(file, buffer, got, &written, NULL) || written != got)
            result = E_FAIL;
    }
    if (buffer != NULL)
        HeapFree(GetProcessHeap(), 0, buffer);
    CloseHandle(file);
    return total == 0 && SUCCEEDED(result) ? E_FAIL : result;
}

static HRESULT render(const wchar_t *input, const wchar_t *output, UINT side)
{
    wchar_t exe[PATH_CHARS], folder[PATH_CHARS], command[PATH_CHARS * 3 + 64];
    if (!find_app(exe, folder))
        return HRESULT_FROM_WIN32(ERROR_FILE_NOT_FOUND);
    if (_snwprintf(command, PATH_CHARS * 3 + 64, L"\"%ls\" --thumbnail \"%ls\" \"%ls\" %u", exe, input, output, side) < 0)
        return E_FAIL;
    command[PATH_CHARS * 3 + 63] = 0;
    STARTUPINFOW startup;
    PROCESS_INFORMATION process;
    ZeroMemory(&startup, sizeof startup);
    ZeroMemory(&process, sizeof process);
    startup.cb = sizeof startup;
    startup.dwFlags = STARTF_USESHOWWINDOW;
    startup.wShowWindow = SW_HIDE;
    if (!CreateProcessW(exe, command, NULL, NULL, FALSE, CREATE_NO_WINDOW, NULL, folder, &startup, &process))
        return HRESULT_FROM_WIN32(GetLastError());
    DWORD code = 1;
    if (WaitForSingleObject(process.hProcess, RENDER_TIMEOUT_MS) == WAIT_OBJECT_0)
        GetExitCodeProcess(process.hProcess, &code);
    else {
        /* Una página que tarda demasiado: sin vista previa. Se espera a que el proceso termine de verdad,
           porque mientras tenga abierto el temporal no se puede borrar. */
        TerminateProcess(process.hProcess, 1);
        WaitForSingleObject(process.hProcess, 5000);
    }
    CloseHandle(process.hThread);
    CloseHandle(process.hProcess);
    return code == 0 ? S_OK : E_FAIL;
}

/* ---------- IThumbnailProvider ---------- */

static HRESULT STDMETHODCALLTYPE provider_QueryInterface(IThumbnailProvider *self, REFIID iid, void **out)
{
    Handler *handler = (Handler *)self;
    if (out == NULL)
        return E_POINTER;
    if (IsEqualIID(iid, &IID_IUnknown) || IsEqualIID(iid, &kIID_IThumbnailProvider))
        *out = &handler->provider;
    else if (IsEqualIID(iid, &kIID_IInitializeWithStream))
        *out = &handler->init;
    else {
        *out = NULL;
        return E_NOINTERFACE;
    }
    InterlockedIncrement(&handler->refs);
    return S_OK;
}

static ULONG STDMETHODCALLTYPE provider_AddRef(IThumbnailProvider *self)
{
    return (ULONG)InterlockedIncrement(&((Handler *)self)->refs);
}

static ULONG STDMETHODCALLTYPE provider_Release(IThumbnailProvider *self)
{
    Handler *handler = (Handler *)self;
    LONG left = InterlockedDecrement(&handler->refs);
    if (left == 0) {
        if (handler->stream != NULL)
            handler->stream->lpVtbl->Release(handler->stream);
        HeapFree(GetProcessHeap(), 0, handler);
        InterlockedDecrement(&g_objects);
    }
    return (ULONG)left;
}

static HRESULT STDMETHODCALLTYPE provider_GetThumbnail(IThumbnailProvider *self, UINT side, HBITMAP *bitmap,
                                                       WTS_ALPHATYPE *alpha)
{
    Handler *handler = (Handler *)self;
    wchar_t folder[PATH_CHARS], extension[16], input[PATH_CHARS], output[PATH_CHARS], draft[PATH_CHARS + 8];
    if (bitmap == NULL)
        return E_POINTER;
    *bitmap = NULL;
    if (alpha != NULL)
        *alpha = WTSAT_RGB;
    if (handler->stream == NULL)
        return E_UNEXPECTED;
    if (side < MIN_SIDE)
        side = MIN_SIDE;
    if (side > MAX_SIDE)
        side = MAX_SIDE;
    DWORD length = GetTempPathW(PATH_CHARS, folder);
    if (length == 0 || length >= PATH_CHARS)
        return E_FAIL;
    input_extension(handler->stream, extension, 16);
    LONG serial = InterlockedIncrement(&g_serial);
    if (_snwprintf(input, PATH_CHARS, L"%lsblackpdf-mini-%lu-%lu-%ld%ls", folder, (unsigned long)GetCurrentProcessId(),
                   (unsigned long)GetTickCount(), (long)serial, extension) < 0
        || _snwprintf(output, PATH_CHARS, L"%lsblackpdf-mini-%lu-%lu-%ld.bmp", folder,
                      (unsigned long)GetCurrentProcessId(), (unsigned long)GetTickCount(), (long)serial) < 0)
        return E_FAIL;
    input[PATH_CHARS - 1] = 0;
    output[PATH_CHARS - 1] = 0;
    HRESULT result = copy_stream(handler->stream, input);
    if (SUCCEEDED(result))
        result = render(input, output, side);
    if (SUCCEEDED(result)) {
        *bitmap = (HBITMAP)LoadImageW(NULL, output, IMAGE_BITMAP, 0, 0, LR_LOADFROMFILE | LR_CREATEDIBSECTION);
        if (*bitmap == NULL)
            result = E_FAIL;
    }
    DeleteFileW(input);
    DeleteFileW(output);
    /* El borrador que BlackPDF escribe antes de dar la imagen por buena, si se quedó a medias. */
    if (_snwprintf(draft, PATH_CHARS + 8, L"%ls.tmp", output) > 0) {
        draft[PATH_CHARS + 7] = 0;
        DeleteFileW(draft);
    }
    return result;
}

static IThumbnailProviderVtbl provider_vtable = {
    provider_QueryInterface, provider_AddRef, provider_Release, provider_GetThumbnail,
};

/* ---------- IInitializeWithStream ---------- */

static HRESULT STDMETHODCALLTYPE init_QueryInterface(IInitializeWithStream *self, REFIID iid, void **out)
{
    return provider_QueryInterface(&HANDLER_FROM_INIT(self)->provider, iid, out);
}

static ULONG STDMETHODCALLTYPE init_AddRef(IInitializeWithStream *self)
{
    return provider_AddRef(&HANDLER_FROM_INIT(self)->provider);
}

static ULONG STDMETHODCALLTYPE init_Release(IInitializeWithStream *self)
{
    return provider_Release(&HANDLER_FROM_INIT(self)->provider);
}

static HRESULT STDMETHODCALLTYPE init_Initialize(IInitializeWithStream *self, IStream *stream, DWORD mode)
{
    Handler *handler = HANDLER_FROM_INIT(self);
    (void)mode;
    if (stream == NULL)
        return E_POINTER;
    if (handler->stream != NULL)
        return HRESULT_FROM_WIN32(ERROR_ALREADY_INITIALIZED);
    stream->lpVtbl->AddRef(stream);
    handler->stream = stream;
    return S_OK;
}

static IInitializeWithStreamVtbl init_vtable = {
    init_QueryInterface, init_AddRef, init_Release, init_Initialize,
};

/* ---------- fábrica de la clase ---------- */

static HRESULT STDMETHODCALLTYPE factory_QueryInterface(IClassFactory *self, REFIID iid, void **out)
{
    if (out == NULL)
        return E_POINTER;
    if (IsEqualIID(iid, &IID_IUnknown) || IsEqualIID(iid, &IID_IClassFactory)) {
        *out = self;
        return S_OK;
    }
    *out = NULL;
    return E_NOINTERFACE;
}

static ULONG STDMETHODCALLTYPE factory_AddRef(IClassFactory *self)
{
    (void)self;
    return 2; /* un único objeto, que dura lo que la biblioteca */
}

static ULONG STDMETHODCALLTYPE factory_Release(IClassFactory *self)
{
    (void)self;
    return 1;
}

static HRESULT STDMETHODCALLTYPE factory_CreateInstance(IClassFactory *self, IUnknown *outer, REFIID iid, void **out)
{
    (void)self;
    if (out == NULL)
        return E_POINTER;
    *out = NULL;
    if (outer != NULL)
        return CLASS_E_NOAGGREGATION;
    Handler *handler = (Handler *)HeapAlloc(GetProcessHeap(), HEAP_ZERO_MEMORY, sizeof(Handler));
    if (handler == NULL)
        return E_OUTOFMEMORY;
    handler->provider.lpVtbl = &provider_vtable;
    handler->init.lpVtbl = &init_vtable;
    handler->refs = 1;
    InterlockedIncrement(&g_objects);
    HRESULT result = provider_QueryInterface(&handler->provider, iid, out);
    provider_Release(&handler->provider);
    return result;
}

static HRESULT STDMETHODCALLTYPE factory_LockServer(IClassFactory *self, BOOL lock)
{
    (void)self;
    if (lock)
        InterlockedIncrement(&g_locks);
    else
        InterlockedDecrement(&g_locks);
    return S_OK;
}

static IClassFactoryVtbl factory_vtable = {
    factory_QueryInterface, factory_AddRef, factory_Release, factory_CreateInstance, factory_LockServer,
};
static IClassFactory factory = {&factory_vtable};

/* ---------- lo que Windows busca en la biblioteca ---------- */

STDAPI DllGetClassObject(REFCLSID clsid, REFIID iid, void **out)
{
    if (out == NULL)
        return E_POINTER;
    *out = NULL;
    if (!IsEqualCLSID(clsid, &CLSID_BlackPdfThumbnail))
        return CLASS_E_CLASSNOTAVAILABLE;
    return factory_QueryInterface(&factory, iid, out);
}

STDAPI DllCanUnloadNow(void)
{
    return g_objects == 0 && g_locks == 0 ? S_OK : S_FALSE;
}

BOOL WINAPI DllMain(HINSTANCE module, DWORD reason, LPVOID reserved)
{
    (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) {
        g_module = module;
        DisableThreadLibraryCalls(module);
    }
    return TRUE;
}
