# BlackPDF - vista previa de los PDF en el Explorador de Windows (blackthumb).
#
# Una biblioteca pequeña en C, sin dependencias: Windows la carga para pedir la miniatura de un PDF y ella se
# la encarga a «BlackPDF.exe --thumbnail». thumbtest es el programa de prueba (native/thumb/build.py --test).

cmake_minimum_required(VERSION 3.24)
project(blackthumb C)

set(CMAKE_C_STANDARD 99)
if (NOT CMAKE_BUILD_TYPE AND NOT CMAKE_CONFIGURATION_TYPES)
	set(CMAKE_BUILD_TYPE Release)
endif()

# Con Visual Studio, la biblioteca de C va dentro: así no depende de VCRUNTIME140.dll, que el equipo del
# usuario puede no tener y que, cargada desde _internal, quedaría bloqueada al actualizar.
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded")

add_library(blackthumb SHARED blackthumb.c blackthumb.def)
set_target_properties(blackthumb PROPERTIES PREFIX "" OUTPUT_NAME "blackthumb")
target_compile_definitions(blackthumb PRIVATE UNICODE _UNICODE _CRT_SECURE_NO_WARNINGS)
target_link_libraries(blackthumb PRIVATE shlwapi ole32 uuid user32)

add_executable(thumbtest thumbtest.c)
target_compile_definitions(thumbtest PRIVATE UNICODE _UNICODE _CRT_SECURE_NO_WARNINGS)
target_link_libraries(thumbtest PRIVATE shlwapi ole32 uuid user32 gdi32 advapi32)

if (MINGW)
	# Sin depender de bibliotecas de mingw en el equipo del usuario.
	target_link_options(blackthumb PRIVATE -static-libgcc)
	target_link_options(thumbtest PRIVATE -static-libgcc -municode)
endif()
