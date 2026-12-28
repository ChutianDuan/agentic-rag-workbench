cmake_minimum_required(VERSION 3.16)

if(NOT CMAKE_TOOLCHAIN_FILE)
    set(_vcpkg_roots)

    if(DEFINED ENV{VCPKG_ROOT})
        list(APPEND _vcpkg_roots "$ENV{VCPKG_ROOT}")
    endif()
    if(DEFINED ENV{VCPKG_INSTALLATION_ROOT})
        list(APPEND _vcpkg_roots "$ENV{VCPKG_INSTALLATION_ROOT}")
    endif()

    find_program(_vcpkg_executable NAMES vcpkg)
    if(_vcpkg_executable)
        get_filename_component(_vcpkg_root_from_executable "${_vcpkg_executable}" DIRECTORY)
        list(APPEND _vcpkg_roots "${_vcpkg_root_from_executable}")
    endif()

    if(DEFINED ENV{HOME})
        list(APPEND _vcpkg_roots "$ENV{HOME}/vcpkg")
    endif()
    list(APPEND _vcpkg_roots "/opt/vcpkg" "/usr/local/vcpkg")

    foreach(_vcpkg_root IN LISTS _vcpkg_roots)
        if(_vcpkg_root AND EXISTS "${_vcpkg_root}/scripts/buildsystems/vcpkg.cmake")
            set(
                CMAKE_TOOLCHAIN_FILE
                "${_vcpkg_root}/scripts/buildsystems/vcpkg.cmake"
                CACHE FILEPATH
                "vcpkg toolchain file"
            )
            message(STATUS "Using vcpkg toolchain: ${CMAKE_TOOLCHAIN_FILE}")
            break()
        endif()
    endforeach()

    unset(_vcpkg_executable CACHE)
    unset(_vcpkg_root_from_executable)
    unset(_vcpkg_roots)
endif()

project(cpp_gateway LANGUAGES CXX)

set(CMAKE_EXPORT_COMPILE_COMMANDS ON)
set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(Drogon CONFIG REQUIRED)

# Drogon also exports client headers and stub symbols in HTTP-only builds.
# Some shared-library packages keep private dependencies out of the link list.
get_target_property(_drogon_links Drogon::Drogon INTERFACE_LINK_LIBRARIES)
get_target_property(_drogon_type Drogon::Drogon TYPE)
string(TOLOWER "${_drogon_links}" _drogon_links)
set(_missing_clients)
if(NOT _drogon_links MATCHES "mysql|mariadb"
   AND NOT TARGET MySQL_lib AND NOT TARGET MySQL::MySQL AND NOT TARGET MariaDB::MariaDB)
    list(APPEND _missing_clients "MySQL")
endif()
if(NOT _drogon_links MATCHES "hiredis"
   AND NOT TARGET hiredis::hiredis AND NOT TARGET Hiredis::Hiredis AND NOT TARGET hiredis)
    list(APPEND _missing_clients "Redis")
endif()
if(_missing_clients)
    list(JOIN _missing_clients " and " _clients)
    set(_reason "Gateway requires Drogon with MySQL and Redis support. The package at ${Drogon_DIR} does not advertise ${_clients}. Select a full build via -DDrogon_DIR=... or install drogon[mysql,redis] with vcpkg.")
    if(_drogon_type STREQUAL "STATIC_LIBRARY")
        message(FATAL_ERROR "${_reason}")
    else()
        message(WARNING "${_reason} Verify the library's private dependencies before starting the gateway.")
    endif()
endif()
find_package(CURL REQUIRED)

add_library(gateway_core STATIC
    src/GatewayRoutes.cc
    src/common/ErrorMapper.cc
    src/common/GatewayConfig.cc
    src/common/GatewaySecurity.cc
    src/clients/PythonApiClient.cc
    src/clients/PythonSSEClient.cc
    src/clients/SseRelay.cc
    src/handlers/ChatHandler.cc
    src/handlers/DocumentHandler.cc
    src/handlers/HealthHandler.cc
    src/handlers/StreamChatHandler.cc
)
target_include_directories(gateway_core PUBLIC ${CMAKE_CURRENT_SOURCE_DIR}/src)
target_link_libraries(gateway_core PUBLIC Drogon::Drogon CURL::libcurl)

add_executable(cpp_gateway src/main.cc)
target_link_libraries(cpp_gateway PRIVATE gateway_core)

include(CTest)
if(BUILD_TESTING)
    add_executable(gateway_tests tests/gateway_tests.cc)
    target_link_libraries(gateway_tests PRIVATE gateway_core)
    add_test(NAME gateway_contracts COMMAND gateway_tests)
    if(UNIX)
        add_test(NAME gateway_uploads COMMAND gateway_tests --uploads)
    endif()
    find_package(Python3 COMPONENTS Interpreter QUIET)
    if(Python3_Interpreter_FOUND)
        add_test(NAME gateway_sse_http COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/http_upstream.py $<TARGET_FILE:gateway_tests>)
        add_test(NAME gateway_agent_http COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/http_upstream.py $<TARGET_FILE:gateway_tests> --gateway)
        set_tests_properties(gateway_sse_http gateway_agent_http PROPERTIES TIMEOUT 20)
    endif()
endif()
