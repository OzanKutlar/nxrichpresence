.PHONY: all clean

all:
	@$(MAKE) -C switch all

clean:
	@$(MAKE) -C switch clean
	@rm -rf build dist
