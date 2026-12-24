# A stand-in for someone else's project. Gets shuttle from an installed package,
# or from its source tree when SHUTTLE_SOURCE_DIR is given. Driven by run.sh.
cmake_minimum_required(VERSION 3.25)
project(shuttle_consumer_test LANGUAGES CXX)

if(SHUTTLE_SOURCE_DIR)
  add_subdirectory(${SHUTTLE_SOURCE_DIR} shuttle_build)
else()
  find_package(shuttle 1.4 REQUIRED)
endif()

enable_testing()
foreach(lib IN ITEMS c core)
  add_executable(use_${lib} use_${lib}.cpp)
  target_link_libraries(use_${lib} PRIVATE shuttle::${lib})
  add_test(NAME use_${lib} COMMAND use_${lib})
endforeach()
