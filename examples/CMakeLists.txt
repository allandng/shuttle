# Built as part of shuttle, or on its own against an installed shuttle:
#   cmake -S examples -B build/examples -DCMAKE_PREFIX_PATH=<install prefix>
cmake_minimum_required(VERSION 3.25)
project(shuttle_examples LANGUAGES C)

if(PROJECT_IS_TOP_LEVEL)
  find_package(shuttle 1.4 REQUIRED)
  enable_testing()
  set(SHUTTLE_BUILD_TESTS ON)
endif()

foreach(role IN ITEMS producer consumer)
  add_executable(shuttle_example_${role} ${role}.c)
  set_target_properties(shuttle_example_${role} PROPERTIES
      C_STANDARD 11 C_STANDARD_REQUIRED ON C_EXTENSIONS OFF)
  target_link_libraries(shuttle_example_${role} PRIVATE shuttle::c)
endforeach()

if(SHUTTLE_BUILD_TESTS)
  add_test(NAME shuttle_example_c
           COMMAND sh ${CMAKE_CURRENT_SOURCE_DIR}/run_pair.sh
                   $<TARGET_FILE:shuttle_example_producer>
                   $<TARGET_FILE:shuttle_example_consumer>)
  set_tests_properties(shuttle_example_c PROPERTIES TIMEOUT 60)

  # The same producer read from Python. Needs python3 and cffi, like the
  # shuttle_cabi_python_test gate, and the package from this source tree.
  if(NOT PROJECT_IS_TOP_LEVEL)
    add_test(NAME shuttle_example_python
             COMMAND sh ${CMAKE_CURRENT_SOURCE_DIR}/run_pair.sh
                     $<TARGET_FILE:shuttle_example_producer>
                     python3 ${CMAKE_CURRENT_SOURCE_DIR}/consumer.py)
    set_tests_properties(shuttle_example_python PROPERTIES
        TIMEOUT 60
        ENVIRONMENT "SHUTTLE_C_LIB=$<TARGET_FILE:shuttle_c>;PYTHONDONTWRITEBYTECODE=1"
        ENVIRONMENT_MODIFICATION
            "PYTHONPATH=path_list_prepend:${shuttle_SOURCE_DIR}/bindings/python")
  endif()
endif()
