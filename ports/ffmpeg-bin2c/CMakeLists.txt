cmake_minimum_required(VERSION 3.10)
project(ffmpeg-bin2c C)

add_executable(bin2c bin2c.c)
install(TARGETS bin2c DESTINATION manual-tools/ffmpeg-bin2c)
